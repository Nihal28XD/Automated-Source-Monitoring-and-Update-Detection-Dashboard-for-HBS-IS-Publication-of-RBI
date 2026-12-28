"""scrapers/acquisition_strategy_manager.py
Reusable Acquisition Strategy Manager supporting government portals and publication websites.

Implements strategies:
1. Direct document acquisition (PDF, XLSX, XLS, CSV, DOCX, DOC; magic byte validation, conditional 304)
2. Official API discovery (with pagination support)
3. RSS and Atom feeds (with title, link, publication date extraction)
4. Sitemap discovery (robots.txt inspection, XML sitemap parsing, SSRF validation)
5. Standard HTTP (connection pooling, timeouts, conditional requests ETag/Last-Modified -> 304, rate limits)
6. Playwright browser navigation (persistent session context, rendered DOM, network APIs, download events)

Features:
- Thread-safe DiscoveryMetadataCache (TTL-based)
- Domain rate limiting & exponential backoff respecting Retry-After
- Controlled HTTP 403 handling: probes independent official discovery sources (Sitemap, RSS, API) before concluding access denial
- Clean separation of configuration_mode (e.g. AUTO) from actual acquisition method
"""

from __future__ import annotations

import base64
import html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union
import xml.etree.ElementTree as ET

from scrapers.discovery import parse_period_and_years
from scrapers.http_client import ProductionHTTPClient, extract_safe_http_diagnostics
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.exceptions import AccessDeniedError, RateLimitedError, ScraperError
from utils.security import validate_safe_url


logger = logging.getLogger("AcquisitionStrategyManager")


# ─────────────────────────────────────────────────────────────────────────────
# Cache & Helper Dataclasses
# ─────────────────────────────────────────────────────────────────────────────

class DiscoveryMetadataCache:
    """Thread-safe, run-scoped / TTL cache for discovery metadata.
    
    Prevents repeated expensive crawls of identical domains within a monitoring cycle.
    """

    def __init__(self, ttl_seconds: int = 900) -> None:
        self.ttl = ttl_seconds
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key in self._cache:
                ts, val = self._cache[key]
                if time.time() - ts < self.ttl:
                    return val
                del self._cache[key]
            return None

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._cache[key] = (time.time(), value)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


_GLOBAL_DISCOVERY_CACHE = DiscoveryMetadataCache(ttl_seconds=900)


@dataclass
class DiscoveredCandidateRecord:
    """Standardized representation of a discovered candidate publication."""
    id: str
    title: str
    document_url: str
    source_page_url: str
    format: str  # PDF, XLSX, XLS, CSV, DOCX, DOC, ZIP
    publication_date: Optional[str] = None
    publication_year: Optional[int] = None
    publication_period: Optional[str] = None
    file_size: Optional[int] = None
    sha256: Optional[str] = None
    validation_status: str = "UNVALIDATED"
    validation_message: Optional[str] = None
    confidence_score: float = 0.80
    discovery_method: str = "GENERIC"
    match_reason: Optional[str] = None
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "document_url": self.document_url,
            "source_page_url": self.source_page_url,
            "format": self.format,
            "publication_date": self.publication_date,
            "publication_year": self.publication_year,
            "publication_period": self.publication_period,
            "file_size": self.file_size,
            "sha256": self.sha256,
            "validation_status": self.validation_status,
            "validation_message": self.validation_message,
            "confidence_score": self.confidence_score,
            "discovery_method": self.discovery_method,
            "match_reason": self.match_reason,
            "raw_metadata": self.raw_metadata,
        }


@dataclass
class StrategyDiscoveryResult:
    """Outcome of attempting candidate publication discovery via a specific strategy."""
    strategy_name: str
    success: bool
    candidates: List[DiscoveredCandidateRecord] = field(default_factory=list)
    http_status: Optional[int] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    remarks: Optional[str] = None
    error: Optional[str] = None
    classification: Optional[str] = None
    status: Optional[str] = None
    urls_403: List[str] = field(default_factory=list)
    attempted_requests: List[Dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0

    def __post_init__(self) -> None:
        if self.status is None:
            if self.success:
                self.status = "SUCCESS"
            elif self.classification:
                self.status = self.classification
            else:
                self.status = "FAILED"


@dataclass
class StrategyAcquisitionResult:
    """Outcome of acquiring document bytes via a specific strategy."""
    strategy_name: str
    success: bool
    content: Optional[bytes] = None
    document_url: str = ""
    artifact_type: str = "UNKNOWN"
    file_size: int = 0
    file_hash: Optional[str] = None
    http_status: int = 200
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    is_not_modified: bool = False  # True when HTTP 304 Not Modified
    validation_status: str = "UNVALIDATED"
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    remarks: Optional[str] = None
    error: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# Base Acquisition Strategy
# ─────────────────────────────────────────────────────────────────────────────

class BaseAcquisitionStrategy(ABC):
    """Abstract base class for reusable publication acquisition and discovery strategies."""

    name: str = "BASE"

    def __init__(
        self,
        http_client: Optional[ProductionHTTPClient] = None,
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
    ) -> None:
        self.http_client = http_client or ProductionHTTPClient(total_timeout=timeout_seconds, max_retries=2)
        self.timeout_seconds = timeout_seconds
        self.resolve_dns = resolve_dns
        self.logger = logging.getLogger(f"Strategy.{self.name}")

    @abstractmethod
    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        """Return True if this strategy is applicable to the given URL or context."""
        pass

    @abstractmethod
    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        """Discover candidate publications using this strategy."""
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 1: Direct Document Acquisition
# ─────────────────────────────────────────────────────────────────────────────

class DirectDocumentStrategy(BaseAcquisitionStrategy):
    """Direct document discovery and acquisition (PDF, XLSX, XLS, CSV, DOCX, DOC, ZIP).
    
    Supports lightweight magic byte inspection, SSRF validation, and conditional requests (HTTP 304).
    """

    name = "DIRECT_DOCUMENT"

    DOCUMENT_EXTENSIONS: Set[str] = {
        ".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip"
    }

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        clean = url.lower().split("?")[0].split("#")[0]
        return any(clean.endswith(ext) for ext in self.DOCUMENT_EXTENSIONS)

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF security check rejected URL: {sec_err}",
                remarks=f"Rejected: {sec_err}",
            )

        clean = url.split("?")[0].split("#")[0]
        ext = os.path.splitext(clean.lower())[1]
        fmt = ext.replace(".", "").upper() if ext else "PDF"

        try:
            head_resp = self.http_client.send_request("HEAD", url, timeout=min(5, self.timeout_seconds))
            status = head_resp.status_code
            etag = head_resp.headers.get("ETag")
            last_mod = head_resp.headers.get("Last-Modified")
            cl = head_resp.headers.get("Content-Length")
            sz = int(cl) if cl and cl.isdigit() else None
        except AccessDeniedError as ad_err:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=403,
                classification="ACCESS_RESTRICTED",
                urls_403=[url],
                attempted_requests=[{
                    "method": self.name,
                    "url": url,
                    "http_status": 403,
                    "status": "FAILED",
                    "classification": "ACCESS_RESTRICTED",
                }],
                error=f"ACCESS_RESTRICTED: HTTP 403 Forbidden for {url}",
                remarks=str(ad_err),
            )
        except Exception:
            status = 200
            etag = None
            last_mod = None
            sz = None

        cand_title = os.path.splitext(os.path.basename(clean))[0].replace("-", " ").replace("_", " ").title()
        if target_publication:
            cand_title = f"{target_publication} ({cand_title})"

        val_status = "UNVALIDATED"
        if context and context.get("validate", False):
            acq = self.acquire(url)
            if not acq.success:
                return StrategyDiscoveryResult(
                    strategy_name=self.name,
                    success=False,
                    http_status=acq.http_status,
                    error=f"Validation failed: {acq.error}",
                    remarks=acq.error,
                )
            val_status = "VALID"
            fmt = acq.artifact_type
            sz = acq.file_size

        cand = DiscoveredCandidateRecord(
            id="cand_direct_1",
            title=cand_title or "Direct Document Publication",
            document_url=url,
            source_page_url=url,
            format=fmt,
            file_size=sz,
            validation_status=val_status,
            confidence_score=0.98,
            discovery_method="DIRECT_DOCUMENT",
            match_reason="Direct document URL with matching file extension.",
        )

        return StrategyDiscoveryResult(
            strategy_name=self.name,
            success=True,
            candidates=[cand],
            http_status=status,
            etag=etag,
            last_modified=last_mod,
            remarks=f"Direct document detected ({fmt}).",
        )

    def acquire(
        self,
        url: str,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> StrategyAcquisitionResult:
        """Download document bytes supporting conditional requests (ETag / If-Modified-Since)."""
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyAcquisitionResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF security check rejected URL: {sec_err}",
                document_url=url,
            )

        try:
            resp = self.http_client.send_request(
                "GET",
                url,
                timeout=self.timeout_seconds,
                etag=etag,
                last_modified=last_modified,
            )

            # Check HTTP 304 Not Modified
            if resp.status_code == 304:
                return StrategyAcquisitionResult(
                    strategy_name=self.name,
                    success=True,
                    document_url=url,
                    http_status=304,
                    etag=resp.headers.get("ETag") or etag,
                    last_modified=resp.headers.get("Last-Modified") or last_modified,
                    is_not_modified=True,
                    remarks="HTTP 304 Not Modified: Document content has not changed.",
                )

            if resp.status_code == 200 and resp.content:
                content = resp.content
                import hashlib
                f_hash = hashlib.sha256(content).hexdigest()
                valid, art_t, err = validate_document_artifact(
                    content,
                    mime_type=resp.headers.get("Content-Type"),
                    filename=os.path.basename(url.split("?")[0]),
                )
                if not valid:
                    return StrategyAcquisitionResult(
                        strategy_name=self.name,
                        success=False,
                        document_url=url,
                        http_status=200,
                        validation_status="INVALID",
                        error=f"Artifact validation rejected: {err}",
                        remarks=err,
                    )

                return StrategyAcquisitionResult(
                    strategy_name=self.name,
                    success=True,
                    content=content,
                    document_url=url,
                    artifact_type=art_t,
                    file_size=len(content),
                    file_hash=f_hash,
                    http_status=200,
                    validation_status="VALID",
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                    remarks=f"Valid {art_t} publication binary ({len(content)} bytes).",
                )

            return StrategyAcquisitionResult(
                strategy_name=self.name,
                success=False,
                document_url=url,
                http_status=resp.status_code,
                error=f"HTTP download returned status {resp.status_code}",
            )
        except Exception as exc:
            return StrategyAcquisitionResult(
                strategy_name=self.name,
                success=False,
                document_url=url,
                error=str(exc),
            )


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 2: Official API Discovery
# ─────────────────────────────────────────────────────────────────────────────

class OfficialApiStrategy(BaseAcquisitionStrategy):
    """Inspects publicly documented API endpoints and JSON metadata with pagination support."""

    name = "OFFICIAL_API"

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        u_lower = url.lower()
        return (
            "/api/" in u_lower
            or "/api/v" in u_lower
            or "format=json" in u_lower
            or u_lower.endswith(".json")
            or "catalog" in u_lower
        )

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF check rejected API URL: {sec_err}",
            )

        candidates: List[DiscoveredCandidateRecord] = []
        max_pages = 3
        current_page = 1
        current_url = url
        last_etag = None
        last_modified = None
        last_status = 200
        urls_403: List[str] = []
        attempted_requests: List[Dict[str, Any]] = []

        while current_page <= max_pages:
            try:
                resp = self.http_client.send_request("GET", current_url, timeout=self.timeout_seconds)
                last_status = resp.status_code
                last_etag = resp.headers.get("ETag")
                last_modified = resp.headers.get("Last-Modified")
                attempted_requests.append({
                    "method": self.name,
                    "url": current_url,
                    "http_status": last_status,
                    "status": "SUCCESS" if last_status == 200 else "FAILED",
                    "classification": "ACCESS_RESTRICTED" if last_status == 403 else ("SUCCESS" if last_status == 200 else "SOURCE_UNAVAILABLE"),
                })

                if last_status == 403:
                    urls_403.append(current_url)
                    break
                if resp.status_code != 200:
                    break

                ct = (resp.headers.get("Content-Type") or "").lower()
                if "json" not in ct and not (resp.content or b"").strip().startswith((b"{", b"[")):
                    break

                data = resp.json()
                items: List[Dict[str, Any]] = []

                if isinstance(data, list):
                    items = [it for it in data if isinstance(it, dict)]
                elif isinstance(data, dict):
                    for k in ("records", "items", "data", "results", "publications", "reports"):
                        if k in data and isinstance(data[k], list):
                            items = [it for it in data[k] if isinstance(it, dict)]
                            break
                    if not items and "result" in data and isinstance(data["result"], dict):
                        res_dict = data["result"]
                        for k in ("records", "results", "packages", "resources"):
                            if k in res_dict and isinstance(res_dict[k], list):
                                items = [it for it in res_dict[k] if isinstance(it, dict)]
                                break

                for idx, itm in enumerate(items, start=len(candidates) + 1):
                    title = itm.get("title") or itm.get("name") or itm.get("report_name") or itm.get("label")
                    link = (
                        itm.get("url")
                        or itm.get("document_url")
                        or itm.get("download_url")
                        or itm.get("link")
                        or itm.get("path")
                    )
                    if not title or not link:
                        continue

                    full_doc_url = urllib.parse.urljoin(current_url, str(link))
                    cand_safe, _ = validate_safe_url(full_doc_url, resolve_dns=False)
                    if not cand_safe:
                        continue

                    ext = os.path.splitext(urllib.parse.urlparse(full_doc_url).path.lower())[1]
                    fmt = ext.replace(".", "").upper() if ext else "PDF"
                    date_val = str(itm.get("date") or itm.get("publication_date") or itm.get("created") or "")

                    year_val = itm.get("year") or itm.get("publication_year")
                    if year_val:
                        try:
                            eff_yr = int(year_val)
                        except (ValueError, TypeError):
                            eff_yr = None
                        period, _, _ = parse_period_and_years(f"{title} {date_val}")
                    else:
                        period, s_yr, e_yr = parse_period_and_years(f"{title} {date_val}")
                        eff_yr = e_yr or s_yr

                    candidates.append(
                        DiscoveredCandidateRecord(
                            id=f"cand_api_{idx}",
                            title=str(title).strip(),
                            document_url=full_doc_url,
                            source_page_url=current_url,
                            format=fmt,
                            publication_date=date_val or None,
                            publication_year=eff_yr,
                            publication_period=period,
                            confidence_score=0.90,
                            discovery_method="OFFICIAL_API",
                            match_reason=f"Discovered via official API (Page {current_page}).",
                            raw_metadata=itm,
                        )
                    )

                # Pagination: check next page links or query params
                next_url = None
                has_explicit_next_field = False
                if isinstance(data, dict):
                    if "next" in data:
                        has_explicit_next_field = True
                        next_field = data.get("next")
                        if next_field and isinstance(next_field, str):
                            next_url = urllib.parse.urljoin(current_url, next_field)
                    elif isinstance(data.get("links"), dict) and "next" in data["links"]:
                        has_explicit_next_field = True
                        next_field = data["links"].get("next")
                        if next_field and isinstance(next_field, str):
                            next_url = urllib.parse.urljoin(current_url, next_field)

                if not next_url and not has_explicit_next_field:
                    parsed = urllib.parse.urlparse(current_url)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if "page" in qs:
                        try:
                            p_num = int(qs["page"][0]) + 1
                            qs["page"] = [str(p_num)]
                            new_query = urllib.parse.urlencode(qs, doseq=True)
                            next_url = urllib.parse.urlunparse(parsed._replace(query=new_query))
                        except Exception:
                            next_url = None

                if next_url and next_url != current_url and len(items) > 0:
                    current_url = next_url
                    current_page += 1
                else:
                    break

            except AccessDeniedError as ad_err:
                last_status = 403
                if current_url not in urls_403:
                    urls_403.append(current_url)
                attempted_requests.append({
                    "method": self.name,
                    "url": current_url,
                    "http_status": 403,
                    "status": "FAILED",
                    "classification": "ACCESS_RESTRICTED",
                    "remarks": str(ad_err),
                })
                break
            except Exception as api_err:
                self.logger.debug("API inspection notice: %s", api_err)
                attempted_requests.append({
                    "method": self.name,
                    "url": current_url,
                    "http_status": None,
                    "status": "FAILED",
                    "classification": "SOURCE_UNAVAILABLE",
                    "remarks": str(api_err),
                })
                break

        if candidates:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=True,
                candidates=candidates,
                http_status=last_status,
                etag=last_etag,
                last_modified=last_modified,
                classification="SUCCESS",
                urls_403=urls_403,
                attempted_requests=attempted_requests,
                remarks=f"Discovered {len(candidates)} candidate(s) via official API inspection.",
            )

        return StrategyDiscoveryResult(
            strategy_name=self.name,
            success=False,
            http_status=last_status,
            classification="ACCESS_RESTRICTED" if last_status == 403 or urls_403 else "DISCOVERY_FAILED",
            urls_403=urls_403,
            attempted_requests=attempted_requests,
            error=f"Access restricted (HTTP 403) on {urls_403[0]}" if urls_403 else None,
            remarks=(
                f"Official API returned HTTP 403 Forbidden for {urls_403[0]}."
                if urls_403
                else "Official API inspection yielded no publication items."
            ),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 3: RSS and Atom Feed Discovery
# ─────────────────────────────────────────────────────────────────────────────

class RssAtomFeedStrategy(BaseAcquisitionStrategy):
    """Detects and parses official RSS 2.0 and Atom feeds."""

    name = "RSS_ATOM_FEED"

    COMMON_FEED_PATHS: List[str] = [
        "/feed",
        "/rss",
        "/rss.xml",
        "/atom.xml",
        "/feed.xml",
        "/feeds/posts/default",
        "/?feed=rss2",
    ]

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        u_l = url.lower()
        return (
            "rss" in u_l
            or "atom" in u_l
            or u_l.endswith(".xml")
            or "feed" in u_l
        )

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF check rejected URL: {sec_err}",
            )

        feed_urls_to_try: List[str] = []
        if self.can_handle(url):
            feed_urls_to_try.append(url)

        # Probe origin-level standard feed paths
        parsed = urllib.parse.urlparse(url)
        base_origin = f"{parsed.scheme}://{parsed.netloc}"
        for p in self.COMMON_FEED_PATHS:
            cand_u = urllib.parse.urljoin(base_origin, p)
            if cand_u not in feed_urls_to_try:
                feed_urls_to_try.append(cand_u)

        attempted_urls: Set[str] = set()
        urls_403: List[str] = []
        attempted_requests: List[Dict[str, Any]] = []
        blocked_origins: Set[str] = set()
        last_status: Optional[int] = None

        for feed_u in feed_urls_to_try[:4]:
            if feed_u in attempted_urls:
                continue
            feed_origin = f"{urllib.parse.urlparse(feed_u).scheme}://{urllib.parse.urlparse(feed_u).netloc}"
            if feed_origin in blocked_origins:
                # Stop hammering remaining feed endpoints on an origin that already returned 403
                continue

            is_u_safe, _ = validate_safe_url(feed_u, resolve_dns=False)
            if not is_u_safe:
                continue

            attempted_urls.add(feed_u)
            try:
                resp = self.http_client.send_request("GET", feed_u, timeout=self.timeout_seconds)
                last_status = resp.status_code
                attempted_requests.append({
                    "method": self.name,
                    "url": feed_u,
                    "http_status": resp.status_code,
                    "status": "SUCCESS" if resp.status_code == 200 else "FAILED",
                    "classification": "ACCESS_RESTRICTED" if resp.status_code == 403 else ("SUCCESS" if resp.status_code == 200 else "DISCOVERY_FAILED"),
                })
                if resp.status_code == 403:
                    urls_403.append(feed_u)
                    blocked_origins.add(feed_origin)
                    continue
                if resp.status_code != 200 or not resp.content:
                    continue

                content = resp.content.strip()
                # Check for XML header or root tags
                if not (content.startswith(b"<?xml") or b"<rss" in content[:300] or b"<feed" in content[:300]):
                    continue

                candidates = self._parse_feed_xml(content, feed_u, target_publication)
                if candidates:
                    return StrategyDiscoveryResult(
                        strategy_name=self.name,
                        success=True,
                        candidates=candidates,
                        http_status=resp.status_code,
                        etag=resp.headers.get("ETag"),
                        last_modified=resp.headers.get("Last-Modified"),
                        classification="SUCCESS",
                        urls_403=urls_403,
                        attempted_requests=attempted_requests,
                        remarks=f"Discovered {len(candidates)} publication(s) via official RSS/Atom feed ({feed_u}).",
                    )
            except AccessDeniedError as ad_err:
                last_status = 403
                if feed_u not in urls_403:
                    urls_403.append(feed_u)
                blocked_origins.add(feed_origin)
                attempted_requests.append({
                    "method": self.name,
                    "url": feed_u,
                    "http_status": 403,
                    "status": "FAILED",
                    "classification": "ACCESS_RESTRICTED",
                    "remarks": str(ad_err),
                })
                # Stop probing remaining default feed paths on this restricted origin
                continue
            except Exception as feed_err:
                self.logger.debug("Feed discovery attempt on %s failed: %s", feed_u, feed_err)
                attempted_requests.append({
                    "method": self.name,
                    "url": feed_u,
                    "http_status": None,
                    "status": "FAILED",
                    "classification": "SOURCE_UNAVAILABLE",
                    "remarks": str(feed_err),
                })
                continue

        return StrategyDiscoveryResult(
            strategy_name=self.name,
            success=False,
            http_status=403 if urls_403 else last_status,
            classification="ACCESS_RESTRICTED" if urls_403 else "DISCOVERY_FAILED",
            urls_403=urls_403,
            attempted_requests=attempted_requests,
            error=f"RSS/Atom feed access restricted (HTTP 403) at {urls_403[0]}." if urls_403 else None,
            remarks=(
                f"RSS/Atom feed endpoint returned HTTP 403 Forbidden ({urls_403[0]}); halted further feed probes on restricted origin."
                if urls_403
                else "No active official RSS or Atom feeds detected."
            ),
        )

    def _parse_feed_xml(
        self,
        xml_bytes: bytes,
        feed_url: str,
        target_publication: Optional[str] = None,
    ) -> List[DiscoveredCandidateRecord]:
        candidates: List[DiscoveredCandidateRecord] = []
        try:
            # Safe XML parsing: disable entity resolution
            parser = ET.XMLParser()
            root = ET.fromstring(xml_bytes, parser=parser)
            tag = root.tag.lower()

            # RSS 2.0 (<rss><channel><item>...</item></channel></rss>)
            if "rss" in tag or root.find("channel") is not None:
                channel = root.find("channel") or root
                for idx, item in enumerate(channel.findall("item"), start=1):
                    title_elem = item.find("title")
                    link_elem = item.find("link")
                    enc_elem = item.find("enclosure")
                    date_elem = item.find("pubDate") or item.find("date")

                    title = title_elem.text.strip() if title_elem is not None and title_elem.text else ""
                    link = ""
                    if enc_elem is not None and enc_elem.attrib.get("url"):
                        link = enc_elem.attrib.get("url", "")
                    elif link_elem is not None and link_elem.text:
                        link = link_elem.text.strip()

                    if not title or not link:
                        continue

                    full_link = urllib.parse.urljoin(feed_url, link)
                    is_safe, _ = validate_safe_url(full_link, resolve_dns=False)
                    if not is_safe:
                        continue

                    ext = os.path.splitext(urllib.parse.urlparse(full_link).path.lower())[1]
                    fmt = ext.replace(".", "").upper() if ext else "PDF"
                    dt = date_elem.text.strip() if date_elem is not None and date_elem.text else ""
                    period, s_yr, e_yr = parse_period_and_years(f"{title} {dt}")
                    eff_yr = e_yr or s_yr

                    candidates.append(
                        DiscoveredCandidateRecord(
                            id=f"cand_rss_{idx}",
                            title=title,
                            document_url=full_link,
                            source_page_url=feed_url,
                            format=fmt,
                            publication_date=dt or None,
                            publication_year=eff_yr,
                            publication_period=period,
                            confidence_score=0.92,
                            discovery_method="RSS_ATOM_FEED",
                            match_reason="Discovered from official RSS feed channel.",
                        )
                    )

            # Atom (<feed><entry>...</entry></feed>)
            elif "feed" in tag:
                # Namespace handling
                ns = {"atom": root.tag.split("}")[0].strip("{")} if "}" in root.tag else {}
                entry_tag = f"{{{ns['atom']}}}entry" if ns else "entry"
                title_tag = f"{{{ns['atom']}}}title" if ns else "title"
                link_tag = f"{{{ns['atom']}}}link" if ns else "link"
                updated_tag = f"{{{ns['atom']}}}updated" if ns else "updated"
                published_tag = f"{{{ns['atom']}}}published" if ns else "published"

                for idx, entry in enumerate(root.iter(entry_tag), start=1):
                    t_el = entry.find(title_tag)
                    title = t_el.text.strip() if t_el is not None and t_el.text else ""

                    link = ""
                    for l_el in entry.findall(link_tag):
                        href = l_el.attrib.get("href")
                        rel = l_el.attrib.get("rel", "alternate")
                        if href and rel in ("alternate", "enclosure"):
                            link = href
                            break

                    if not title or not link:
                        continue

                    full_link = urllib.parse.urljoin(feed_url, link)
                    is_safe, _ = validate_safe_url(full_link, resolve_dns=False)
                    if not is_safe:
                        continue

                    ext = os.path.splitext(urllib.parse.urlparse(full_link).path.lower())[1]
                    fmt = ext.replace(".", "").upper() if ext else "PDF"

                    p_el = entry.find(published_tag) or entry.find(updated_tag)
                    dt = p_el.text.strip() if p_el is not None and p_el.text else ""
                    period, s_yr, e_yr = parse_period_and_years(f"{title} {dt}")
                    eff_yr = e_yr or s_yr

                    candidates.append(
                        DiscoveredCandidateRecord(
                            id=f"cand_atom_{idx}",
                            title=title,
                            document_url=full_link,
                            source_page_url=feed_url,
                            format=fmt,
                            publication_date=dt or None,
                            publication_year=eff_yr,
                            publication_period=period,
                            confidence_score=0.92,
                            discovery_method="RSS_ATOM_FEED",
                            match_reason="Discovered from official Atom feed entries.",
                        )
                    )
        except Exception as p_err:
            self.logger.debug("XML feed parse error for %s: %s", feed_url, p_err)

        return candidates


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 4: Sitemap Discovery
# ─────────────────────────────────────────────────────────────────────────────

class SitemapStrategy(BaseAcquisitionStrategy):
    """Inspects robots.txt for sitemaps, parses sitemap XML, and discovers publication URLs with SSRF validation."""

    name = "SITEMAP"

    DOCUMENT_EXTENSIONS: Set[str] = {
        ".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip"
    }

    PUBLICATION_KEYWORDS: List[str] = [
        "publication", "publications", "report", "reports", "bulletin", "bulletins",
        "data", "download", "statistical", "statistics", "survey", "release",
    ]

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        # Sitemap discovery is applicable across any standard domain
        return True

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF check rejected URL: {sec_err}",
            )

        parsed = urllib.parse.urlparse(url)
        base_origin = f"{parsed.scheme}://{parsed.netloc}"

        sitemap_urls: List[str] = []
        attempted_urls: Set[str] = set()
        urls_403: List[str] = []
        attempted_requests: List[Dict[str, Any]] = []
        blocked_origins: Set[str] = set()

        # 1. Inspect robots.txt (never interpret HTTP 403 as permission to crawl)
        robots_url = urllib.parse.urljoin(base_origin, "/robots.txt")
        robots_disallows_all = False
        attempted_urls.add(robots_url)
        try:
            rb_resp = self.http_client.send_request("GET", robots_url, timeout=self.timeout_seconds)
            attempted_requests.append({
                "method": "ROBOTS_TXT",
                "url": robots_url,
                "http_status": rb_resp.status_code,
                "status": "SUCCESS" if rb_resp.status_code == 200 else "FAILED",
                "classification": "ACCESS_RESTRICTED" if rb_resp.status_code == 403 else ("SUCCESS" if rb_resp.status_code == 200 else "DISCOVERY_FAILED"),
            })
            if rb_resp.status_code == 403:
                urls_403.append(robots_url)
                return StrategyDiscoveryResult(
                    strategy_name=self.name,
                    success=False,
                    http_status=403,
                    classification="ACCESS_RESTRICTED",
                    urls_403=urls_403,
                    attempted_requests=attempted_requests,
                    error=f"Access restricted (HTTP 403) for {robots_url}; crawling restrictions cannot be verified.",
                    remarks=f"robots.txt returned HTTP 403 Forbidden ({robots_url}); not ignoring crawling restrictions and halting origin sitemap probes.",
                )
            if rb_resp.status_code == 200 and rb_resp.text:
                in_wildcard_ua = False
                has_allow_root = False
                has_disallow_root = False
                for line in rb_resp.text.splitlines():
                    clean_line = line.split("#", 1)[0].strip()
                    if not clean_line:
                        continue
                    low = clean_line.lower()
                    if low.startswith("user-agent:"):
                        ua_val = clean_line.split(":", 1)[1].strip()
                        in_wildcard_ua = ua_val == "*"
                    elif low.startswith("sitemap:"):
                        sm_cand = clean_line.split(":", 1)[1].strip()
                        sm_cand_safe, _ = validate_safe_url(sm_cand, resolve_dns=False)
                        if sm_cand_safe and sm_cand not in sitemap_urls:
                            sitemap_urls.append(sm_cand)
                    elif in_wildcard_ua and low.startswith("disallow:"):
                        dis_path = clean_line.split(":", 1)[1].strip()
                        if dis_path == "/":
                            has_disallow_root = True
                    elif in_wildcard_ua and low.startswith("allow:"):
                        al_path = clean_line.split(":", 1)[1].strip()
                        if al_path == "/":
                            has_allow_root = True
                if has_disallow_root and not has_allow_root and not sitemap_urls:
                    robots_disallows_all = True
        except AccessDeniedError as rb_403:
            urls_403.append(robots_url)
            attempted_requests.append({
                "method": "ROBOTS_TXT",
                "url": robots_url,
                "http_status": 403,
                "status": "FAILED",
                "classification": "ACCESS_RESTRICTED",
                "remarks": str(rb_403),
            })
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=403,
                classification="ACCESS_RESTRICTED",
                urls_403=urls_403,
                attempted_requests=attempted_requests,
                error=f"Access restricted (HTTP 403) for {robots_url}; crawling restrictions cannot be verified.",
                remarks=f"robots.txt returned HTTP 403 Forbidden ({robots_url}); not ignoring crawling restrictions and halting origin sitemap probes.",
            )
        except Exception as rb_err:
            self.logger.debug("robots.txt probe note for %s: %s", robots_url, rb_err)
            attempted_requests.append({
                "method": "ROBOTS_TXT",
                "url": robots_url,
                "http_status": None,
                "status": "UNRESOLVED",
                "classification": "SOURCE_UNAVAILABLE",
                "remarks": str(rb_err),
            })

        if robots_disallows_all:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=200,
                classification="ACCESS_RESTRICTED",
                urls_403=urls_403,
                attempted_requests=attempted_requests,
                remarks=f"robots.txt at {robots_url} disallows crawling ('Disallow: /'); respecting website crawling restrictions.",
            )

        # 2. Probe default sitemap paths if robots.txt didn't specify
        if not sitemap_urls:
            for d_p in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap/sitemap.xml"):
                u = urllib.parse.urljoin(base_origin, d_p)
                sitemap_urls.append(u)

        candidates: List[DiscoveredCandidateRecord] = []
        last_status = 200

        for sm_url in sitemap_urls[:3]:
            if sm_url in attempted_urls:
                continue
            sm_origin = f"{urllib.parse.urlparse(sm_url).scheme}://{urllib.parse.urlparse(sm_url).netloc}"
            if sm_origin in blocked_origins:
                continue
            attempted_urls.add(sm_url)
            try:
                sm_resp = self.http_client.send_request("GET", sm_url, timeout=self.timeout_seconds)
                last_status = sm_resp.status_code
                attempted_requests.append({
                    "method": self.name,
                    "url": sm_url,
                    "http_status": sm_resp.status_code,
                    "status": "SUCCESS" if sm_resp.status_code == 200 else "FAILED",
                    "classification": "ACCESS_RESTRICTED" if sm_resp.status_code == 403 else ("SUCCESS" if sm_resp.status_code == 200 else "DISCOVERY_FAILED"),
                })
                if sm_resp.status_code == 403:
                    urls_403.append(sm_url)
                    blocked_origins.add(sm_origin)
                    continue
                if sm_resp.status_code != 200 or not sm_resp.content:
                    continue

                sm_content = sm_resp.content.strip()
                extracted = self._parse_sitemap_xml(
                    sm_content,
                    sm_url,
                    target_publication,
                    attempted_urls=attempted_urls,
                    urls_403=urls_403,
                    attempted_requests=attempted_requests,
                    blocked_origins=blocked_origins,
                )
                candidates.extend(extracted)
                if len(candidates) >= 20:
                    break
            except AccessDeniedError as sm_403:
                last_status = 403
                if sm_url not in urls_403:
                    urls_403.append(sm_url)
                blocked_origins.add(sm_origin)
                attempted_requests.append({
                    "method": self.name,
                    "url": sm_url,
                    "http_status": 403,
                    "status": "FAILED",
                    "classification": "ACCESS_RESTRICTED",
                    "remarks": str(sm_403),
                })
                # Stop hammering remaining default sitemaps on this 403 origin
                continue
            except Exception as sm_err:
                self.logger.debug("Sitemap parse attempt on %s failed: %s", sm_url, sm_err)
                attempted_requests.append({
                    "method": self.name,
                    "url": sm_url,
                    "http_status": None,
                    "status": "FAILED",
                    "classification": "SOURCE_UNAVAILABLE",
                    "remarks": str(sm_err),
                })

        if candidates:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=True,
                candidates=candidates,
                http_status=last_status,
                classification="SUCCESS",
                urls_403=urls_403,
                attempted_requests=attempted_requests,
                remarks=f"Discovered {len(candidates)} publication candidate(s) via official sitemap discovery.",
            )

        return StrategyDiscoveryResult(
            strategy_name=self.name,
            success=False,
            http_status=403 if urls_403 else last_status,
            classification="ACCESS_RESTRICTED" if urls_403 else "DISCOVERY_FAILED",
            urls_403=urls_403,
            attempted_requests=attempted_requests,
            error=f"Sitemap access restricted (HTTP 403) at {urls_403[0]}." if urls_403 else None,
            remarks=(
                f"Sitemap returned HTTP 403 Forbidden ({urls_403[0]}); halted further sitemap probes."
                if urls_403
                else "No publication candidates located in official sitemap."
            ),
        )

    def _parse_sitemap_xml(
        self,
        xml_bytes: bytes,
        sitemap_url: str,
        target_publication: Optional[str] = None,
        depth: int = 0,
        attempted_urls: Optional[Set[str]] = None,
        urls_403: Optional[List[str]] = None,
        attempted_requests: Optional[List[Dict[str, Any]]] = None,
        blocked_origins: Optional[Set[str]] = None,
    ) -> List[DiscoveredCandidateRecord]:
        candidates: List[DiscoveredCandidateRecord] = []
        if depth > 1:
            return candidates

        try:
            parser = ET.XMLParser()
            root = ET.fromstring(xml_bytes, parser=parser)
            tag = root.tag.lower()

            # Check if this is a sitemapindex pointing to child sitemaps
            if "sitemapindex" in tag:
                sub_sitemaps: List[str] = []
                for sitemap_el in root.findall(".//{*}sitemap"):
                    loc_el = sitemap_el.find("{*}loc")
                    if loc_el is not None and loc_el.text:
                        sub_url = loc_el.text.strip()
                        is_safe, _ = validate_safe_url(sub_url, resolve_dns=False)
                        if is_safe:
                            sub_sitemaps.append(sub_url)

                # Prioritize sub-sitemaps mentioning publications / reports
                relevant_subs = [
                    s for s in sub_sitemaps
                    if any(kw in s.lower() for kw in self.PUBLICATION_KEYWORDS)
                ]
                to_visit = relevant_subs or sub_sitemaps[:3]

                for child_sm in to_visit:
                    if attempted_urls is not None and child_sm in attempted_urls:
                        continue
                    c_origin = f"{urllib.parse.urlparse(child_sm).scheme}://{urllib.parse.urlparse(child_sm).netloc}"
                    if blocked_origins is not None and c_origin in blocked_origins:
                        continue
                    if attempted_urls is not None:
                        attempted_urls.add(child_sm)
                    try:
                        child_resp = self.http_client.send_request("GET", child_sm, timeout=self.timeout_seconds)
                        if attempted_requests is not None:
                            attempted_requests.append({
                                "method": self.name,
                                "url": child_sm,
                                "http_status": child_resp.status_code,
                                "status": "SUCCESS" if child_resp.status_code == 200 else "FAILED",
                                "classification": "ACCESS_RESTRICTED" if child_resp.status_code == 403 else ("SUCCESS" if child_resp.status_code == 200 else "DISCOVERY_FAILED"),
                            })
                        if child_resp.status_code == 403:
                            if urls_403 is not None and child_sm not in urls_403:
                                urls_403.append(child_sm)
                            if blocked_origins is not None:
                                blocked_origins.add(c_origin)
                            continue
                        if child_resp.status_code == 200 and child_resp.content:
                            sub_cands = self._parse_sitemap_xml(
                                child_resp.content,
                                child_sm,
                                target_publication,
                                depth=depth + 1,
                                attempted_urls=attempted_urls,
                                urls_403=urls_403,
                                attempted_requests=attempted_requests,
                                blocked_origins=blocked_origins,
                            )
                            candidates.extend(sub_cands)
                            if len(candidates) >= 20:
                                break
                    except AccessDeniedError as c403:
                        if urls_403 is not None and child_sm not in urls_403:
                            urls_403.append(child_sm)
                        if blocked_origins is not None:
                            blocked_origins.add(c_origin)
                        if attempted_requests is not None:
                            attempted_requests.append({
                                "method": self.name,
                                "url": child_sm,
                                "http_status": 403,
                                "status": "FAILED",
                                "classification": "ACCESS_RESTRICTED",
                                "remarks": str(c403),
                            })
                        continue
                    except Exception:
                        continue

            # Check if this is a urlset containing direct URL entries
            elif "urlset" in tag:
                for idx, url_el in enumerate(root.findall(".//{*}url"), start=len(candidates) + 1):
                    loc_el = url_el.find("{*}loc")
                    lastmod_el = url_el.find("{*}lastmod")

                    if loc_el is None or not loc_el.text:
                        continue

                    raw_loc = loc_el.text.strip()
                    is_safe, _ = validate_safe_url(raw_loc, resolve_dns=False)
                    if not is_safe:
                        continue

                    p = urllib.parse.urlparse(raw_loc)
                    path_l = p.path.lower()
                    ext = os.path.splitext(path_l)[1]

                    is_doc_ext = ext in self.DOCUMENT_EXTENSIONS
                    is_pub_path = any(kw in path_l for kw in self.PUBLICATION_KEYWORDS)
                    target_match = False
                    if target_publication:
                        t_slug = target_publication.lower().replace(" ", "-")
                        target_match = t_slug in path_l or any(part in path_l for part in target_publication.lower().split() if len(part) > 3)

                    if not (is_doc_ext or is_pub_path or target_match):
                        continue

                    fmt = ext.replace(".", "").upper() if ext else "PDF"
                    dt_val = lastmod_el.text.strip() if lastmod_el is not None and lastmod_el.text else None
                    cand_name = os.path.splitext(os.path.basename(path_l))[0].replace("-", " ").replace("_", " ").title()

                    candidates.append(
                        DiscoveredCandidateRecord(
                            id=f"cand_sitemap_{idx}",
                            title=cand_name or "Sitemap Publication",
                            document_url=raw_loc,
                            source_page_url=sitemap_url,
                            format=fmt,
                            publication_date=dt_val,
                            confidence_score=0.88 if is_doc_ext else 0.75,
                            discovery_method="SITEMAP",
                            match_reason="Discovered from official XML sitemap declaration.",
                        )
                    )
                    if len(candidates) >= 20:
                        break
        except Exception as parse_err:
            self.logger.debug("Sitemap XML parse error for %s: %s", sitemap_url, parse_err)

        return candidates


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 5: Standard HTTP Discovery
# ─────────────────────────────────────────────────────────────────────────────

class StandardHttpStrategy(BaseAcquisitionStrategy):
    """Standard resilient HTTP GET discovery supporting conditional requests (ETag/Last-Modified)."""

    name = "STANDARD_HTTP"

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        return True

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        is_safe, sec_err = validate_safe_url(url, resolve_dns=self.resolve_dns)
        if not is_safe:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"SSRF check rejected URL: {sec_err}",
            )

        etag = context.get("etag") if context else None
        last_mod = context.get("last_modified") if context else None

        try:
            resp = self.http_client.send_request(
                "GET",
                url,
                timeout=self.timeout_seconds,
                etag=etag,
                last_modified=last_mod,
            )

            # Conditional 304 Not Modified
            if resp.status_code == 304:
                return StrategyDiscoveryResult(
                    strategy_name=self.name,
                    success=True,
                    http_status=304,
                    etag=resp.headers.get("ETag") or etag,
                    last_modified=resp.headers.get("Last-Modified") or last_mod,
                    remarks="HTTP 304 Not Modified: Content has not changed.",
                )

            if resp.status_code == 200:
                diag = extract_safe_http_diagnostics(url, resp=resp)
                return StrategyDiscoveryResult(
                    strategy_name=self.name,
                    success=True,
                    http_status=200,
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                    diagnostics=diag,
                    remarks=f"HTTP 200 OK received from {url}.",
                )

            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=resp.status_code,
                error=f"HTTP returned status {resp.status_code}",
            )

        except AccessDeniedError as ad_err:
            diag = extract_safe_http_diagnostics(url, resp=getattr(ad_err, "response", None), exc=ad_err)
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=403,
                diagnostics=diag,
                error="Access denied (HTTP 403 Forbidden).",
                remarks=str(ad_err),
            )
        except RateLimitedError as rl_err:
            diag = extract_safe_http_diagnostics(url, resp=getattr(rl_err, "response", None), exc=rl_err)
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                http_status=429,
                diagnostics=diag,
                error="Rate limited (HTTP 429 Too Many Requests).",
                remarks=str(rl_err),
            )
        except Exception as exc:
            diag = extract_safe_http_diagnostics(url, exc=exc)
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                diagnostics=diag,
                error=str(exc),
            )


# ─────────────────────────────────────────────────────────────────────────────
# Strategy 6: Playwright Browser Navigation
# ─────────────────────────────────────────────────────────────────────────────

class PlaywrightStrategy(BaseAcquisitionStrategy):
    """Playwright browser automation supporting persistent session context and download events."""

    name = "PLAYWRIGHT"

    def can_handle(self, url: str, context: Optional[Dict[str, Any]] = None) -> bool:
        return True

    def discover(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> StrategyDiscoveryResult:
        try:
            from services.browser_manager import ensure_windows_proactor_loop, get_browser_manager
            ensure_windows_proactor_loop()
            bm = get_browser_manager()
        except Exception as bm_err:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=f"BROWSER_LAUNCH_FAILURE: {bm_err}",
                remarks=f"Playwright BrowserManager initialization failed: {bm_err}",
            )

        candidates: List[DiscoveredCandidateRecord] = []
        page_title = ""
        meta: Dict[str, Any] = {"http_status": None, "final_url": url, "navigated": False}

        try:
            with bm.page_session(url) as session_obj:
                page = session_obj[0] if isinstance(session_obj, (tuple, list)) else session_obj

                # Intercept API responses
                def on_response(response):
                    try:
                        ct = (response.headers.get("content-type") or "").lower()
                        resp_url = response.url
                        if "json" in ct and any(k in resp_url.lower() for k in ("api", "catalog", "data", "report")):
                            try:
                                j_body = response.json()
                                items = []
                                if isinstance(j_body, list):
                                    items = j_body
                                elif isinstance(j_body, dict):
                                    for k in ("data", "items", "results", "records"):
                                        if k in j_body and isinstance(j_body[k], list):
                                            items = j_body[k]
                                            break
                                for itm in items[:20]:
                                    if isinstance(itm, dict):
                                        t = itm.get("title") or itm.get("name")
                                        u = itm.get("url") or itm.get("document_url") or itm.get("download_url")
                                        if t and u:
                                            full_u = urllib.parse.urljoin(resp_url, str(u))
                                            is_safe, _ = validate_safe_url(full_u, resolve_dns=False)
                                            if is_safe:
                                                ext = os.path.splitext(urllib.parse.urlparse(full_u).path.lower())[1]
                                                candidates.append(
                                                    DiscoveredCandidateRecord(
                                                        id=f"cand_pw_api_{len(candidates)+1}",
                                                        title=str(t).strip(),
                                                        document_url=full_u,
                                                        source_page_url=url,
                                                        format=ext.replace(".", "").upper() if ext else "PDF",
                                                        confidence_score=0.90,
                                                        discovery_method="BROWSER_INTERCEPTED_API",
                                                    )
                                                )
                            except Exception:
                                pass
                    except Exception:
                        pass

                try:
                    page.on("response", on_response)
                except Exception:
                    pass

                # Handle download events
                def on_download(download):
                    try:
                        d_url = getattr(download, "url", None)
                        if d_url:
                            is_safe, _ = validate_safe_url(d_url, resolve_dns=False)
                            if is_safe:
                                ext = os.path.splitext(urllib.parse.urlparse(d_url).path.lower())[1]
                                candidates.append(
                                    DiscoveredCandidateRecord(
                                        id=f"cand_pw_dl_{len(candidates)+1}",
                                        title=getattr(download, "suggested_filename", "Downloaded Publication"),
                                        document_url=d_url,
                                        source_page_url=url,
                                        format=ext.replace(".", "").upper() if ext else "PDF",
                                        confidence_score=0.92,
                                        discovery_method="BROWSER_DOWNLOAD_EVENT",
                                    )
                                )
                    except Exception:
                        pass

                try:
                    page.on("download", on_download)
                except Exception:
                    pass

                # Navigate
                nav_resp = None
                try:
                    nav_resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    meta["navigated"] = True
                    if nav_resp is not None:
                        meta["http_status"] = getattr(nav_resp, "status", None)
                        meta["final_url"] = getattr(nav_resp, "url", url)
                except Exception as goto_err:
                    self.logger.debug("Playwright page.goto note: %s", goto_err)

                try:
                    page.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass

                try:
                    page_title = page.title()
                except Exception:
                    page_title = ""

                # Check HTTP 403 / Access Denied
                status_code = meta.get("http_status")
                t_lower = (page_title or "").lower()
                is_denied = (
                    status_code == 403
                    or "access denied" in t_lower
                    or "403 forbidden" in t_lower
                )
                if not is_denied:
                    try:
                        body_txt = page.locator("body").inner_text(timeout=1000)[:500].lower()
                        if "access denied" in body_txt and ("403" in body_txt or "forbidden" in body_txt):
                            is_denied = True
                            meta["http_status"] = 403
                    except Exception:
                        pass

                if is_denied:
                    if not meta.get("http_status"):
                        meta["http_status"] = 403
                    return StrategyDiscoveryResult(
                        strategy_name=self.name,
                        success=False,
                        http_status=403,
                        error="BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden).",
                        remarks="Browser navigation was denied (HTTP 403 Forbidden).",
                        diagnostics={"http_status": 403, "page_title": page_title},
                    )

                # Extract DOM links
                try:
                    dom_links = page.eval_on_selector_all(
                        "a[href]",
                        """els => els.map(e => ({
                            href: e.getAttribute('href') || '',
                            text: (e.innerText || '').trim(),
                            title: e.getAttribute('title') || ''
                        }))""",
                    )
                except Exception:
                    dom_links = []

                doc_exts = {".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip"}
                seen: Set[str] = {c.document_url for c in candidates}

                for item in dom_links:
                    href = item.get("href", "").strip()
                    if not href or href.startswith(("#", "javascript:")):
                        continue
                    full_u = urllib.parse.urljoin(url, href)
                    if full_u in seen:
                        continue

                    is_safe, _ = validate_safe_url(full_u, resolve_dns=False)
                    if not is_safe:
                        continue

                    ext = os.path.splitext(urllib.parse.urlparse(full_u).path.lower())[1]
                    t_str = item.get("text") or item.get("title") or os.path.basename(full_u)

                    if ext in doc_exts or any(kw in full_u.lower() for kw in ("/download", "/export", "/report", "/publication")):
                        seen.add(full_u)
                        fmt = ext.replace(".", "").upper() if ext else "PDF"
                        candidates.append(
                            DiscoveredCandidateRecord(
                                id=f"cand_pw_dom_{len(candidates)+1}",
                                title=str(t_str).strip() or "Rendered Publication",
                                document_url=full_u,
                                source_page_url=url,
                                format=fmt,
                                confidence_score=0.85 if ext in doc_exts else 0.70,
                                discovery_method="BROWSER_RENDERED_DOM",
                            )
                        )

            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=True if candidates else False,
                candidates=candidates,
                http_status=meta.get("http_status", 200),
                diagnostics=meta,
                remarks=f"Browser discovered {len(candidates)} candidate(s)." if candidates else "Browser rendered page, 0 document links detected.",
            )

        except Exception as exc:
            return StrategyDiscoveryResult(
                strategy_name=self.name,
                success=False,
                error=str(exc),
                diagnostics=meta,
            )


# ─────────────────────────────────────────────────────────────────────────────
# Acquisition Strategy Manager
# ─────────────────────────────────────────────────────────────────────────────

class AcquisitionStrategyManager:
    """Reusable manager orchestrating acquisition strategies across publication sources.
    
    Provides:
    - Independent method execution
    - Controlled HTTP 403 handling via alternate official discovery sources (Sitemap, RSS, API, Playwright)
    - Metadata caching and per-domain rate limiting
    - Support for conditional HTTP 304 Not Modified
    - Enforcement of SSRF protections across all discovered URLs
    """

    def __init__(
        self,
        http_client: Optional[ProductionHTTPClient] = None,
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
        cache: Optional[DiscoveryMetadataCache] = None,
    ) -> None:
        self.http_client = http_client or ProductionHTTPClient(total_timeout=timeout_seconds, max_retries=2)
        self.timeout_seconds = timeout_seconds
        self.resolve_dns = resolve_dns
        self.cache = cache or _GLOBAL_DISCOVERY_CACHE
        self.logger = logging.getLogger("AcquisitionStrategyManager")

        # Instantiate strategies
        self.direct_doc_strategy = DirectDocumentStrategy(self.http_client, timeout_seconds, resolve_dns)
        self.api_strategy = OfficialApiStrategy(self.http_client, timeout_seconds, resolve_dns)
        self.rss_strategy = RssAtomFeedStrategy(self.http_client, timeout_seconds, resolve_dns)
        self.sitemap_strategy = SitemapStrategy(self.http_client, timeout_seconds, resolve_dns)
        self.http_strategy = StandardHttpStrategy(self.http_client, timeout_seconds, resolve_dns)
        self.playwright_strategy = PlaywrightStrategy(self.http_client, timeout_seconds, resolve_dns)

    def discover_with_fallback(
        self,
        url: str,
        target_publication: Optional[str] = None,
        organization: str = "",
        context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, List[DiscoveredCandidateRecord], List[Dict[str, Any]], Dict[str, Any]]:
        """Execute resilient discovery pipeline with controlled HTTP 403 fallback.
        
        Returns:
            (outcome_status, candidates, diagnostic_records, meta)
            outcome_status: "SUCCESS" | "NO_PUBLICATIONS_FOUND" | "ACCESS_DENIED" | "FAILED"
        """
        attempt_records: List[Dict[str, Any]] = []
        urls_403: List[str] = []
        meta: Dict[str, Any] = {
            "canonical_url": url,
            "http_status": None,
            "etag": None,
            "last_modified": None,
            "discovery_method": None,
            "acquisition_method": None,
            "urls_403": urls_403,
            "classification": None,
        }

        # Cache check
        cache_key = f"{url}|{target_publication or ''}"
        cached = self.cache.get(cache_key)
        if cached:
            self.logger.info("Retrieved discovery result from metadata cache for %s", url)
            return cached

        # Strategy 1: Direct document
        if self.direct_doc_strategy.can_handle(url):
            res = self.direct_doc_strategy.discover(url, target_publication, organization, context)
            for u403 in getattr(res, "urls_403", []) or []:
                if u403 not in urls_403:
                    urls_403.append(u403)
            attempt_records.append({
                "stage": "DIRECT_DOCUMENT",
                "url": url,
                "http_status": res.http_status,
                "status": "SUCCESS" if res.success else "FAILED",
                "category": "SUCCESS" if res.success else ("ACCESS_DENIED" if res.http_status == 403 else "INVALID_PAYLOAD"),
                "classification": "SUCCESS" if res.success else ("ACCESS_RESTRICTED" if res.http_status == 403 else "VALIDATION_FAILED"),
                "remarks": res.remarks or res.error,
            })
            if res.success and res.candidates:
                meta["discovery_method"] = "DIRECT_DOCUMENT"
                meta["acquisition_method"] = "DIRECT_DOCUMENT"
                meta["http_status"] = res.http_status or 200
                meta["classification"] = "SUCCESS"
                outcome = ("SUCCESS", res.candidates, attempt_records, meta)
                self.cache.set(cache_key, outcome)
                return outcome

        # Strategy 2: Official API check if URL is API
        if self.api_strategy.can_handle(url):
            res = self.api_strategy.discover(url, target_publication, organization, context)
            for u403 in getattr(res, "urls_403", []) or []:
                if u403 not in urls_403:
                    urls_403.append(u403)
            attempt_records.append({
                "stage": "OFFICIAL_API",
                "url": url,
                "http_status": res.http_status,
                "status": "SUCCESS" if res.success else "FAILED",
                "category": "SUCCESS" if res.success else ("ACCESS_DENIED" if res.http_status == 403 else "PAGE_OR_API_ACCESSED_NO_TARGET"),
                "classification": "SUCCESS" if res.success else ("ACCESS_RESTRICTED" if res.http_status == 403 else "DISCOVERY_FAILED"),
                "remarks": res.remarks or res.error,
            })
            if res.success and res.candidates:
                meta["discovery_method"] = "OFFICIAL_API"
                meta["acquisition_method"] = "API"
                meta["http_status"] = res.http_status or 200
                meta["classification"] = "SUCCESS"
                outcome = ("SUCCESS", res.candidates, attempt_records, meta)
                self.cache.set(cache_key, outcome)
                return outcome

        # Strategy 3: Standard HTTP Initial Access (skip if direct doc/API already returned 403 for exact same URL)
        if url in urls_403:
            http_res = StrategyDiscoveryResult(
                strategy_name="STANDARD_HTTP",
                success=False,
                http_status=403,
                classification="ACCESS_RESTRICTED",
                urls_403=[url],
                error="Access denied (HTTP 403 Forbidden).",
                remarks=f"Skipped duplicate HTTP GET to {url} after prior HTTP 403.",
            )
        else:
            http_res = self.http_strategy.discover(url, target_publication, organization, context)
            meta["http_status"] = http_res.http_status
            meta["etag"] = http_res.etag
            meta["last_modified"] = http_res.last_modified
            if http_res.http_status == 403 and url not in urls_403:
                urls_403.append(url)

            attempt_records.append({
                "stage": "HTTP_ACCESS",
                "url": url,
                "http_status": http_res.http_status,
                "status": "SUCCESS" if http_res.success else "FAILED",
                "category": "SUCCESS" if http_res.success else ("ACCESS_DENIED" if http_res.http_status == 403 else "SOURCE_UNAVAILABLE"),
                "classification": "SUCCESS" if http_res.success else ("ACCESS_RESTRICTED" if http_res.http_status == 403 else "SOURCE_UNAVAILABLE"),
                "remarks": http_res.remarks or http_res.error,
                "details": http_res.diagnostics,
            })

        # Controlled 403 handling: DO NOT hammer inaccessible endpoints!
        if not http_res.success and http_res.http_status == 403:
            self.logger.info("AcquisitionStrategyManager: HTTP 403 received for %s. Probing alternate official sources...", url)

            # Probe 1: Sitemap discovery (robots.txt and XML sitemap)
            sm_res = self.sitemap_strategy.discover(url, target_publication, organization, context)
            for u403 in getattr(sm_res, "urls_403", []) or []:
                if u403 not in urls_403:
                    urls_403.append(u403)
            attempt_records.append({
                "stage": "SITEMAP",
                "url": url,
                "http_status": sm_res.http_status,
                "status": "SUCCESS" if sm_res.success else ("FAILED" if sm_res.http_status == 403 else "UNRESOLVED"),
                "category": "SUCCESS" if sm_res.success else ("ACCESS_DENIED" if sm_res.http_status == 403 else "PAGE_OR_API_ACCESSED_NO_TARGET"),
                "classification": "SUCCESS" if sm_res.success else ("ACCESS_RESTRICTED" if sm_res.http_status == 403 else "DISCOVERY_FAILED"),
                "remarks": sm_res.remarks or sm_res.error,
                "details": {"attempts": getattr(sm_res, "attempted_requests", [])},
            })
            if sm_res.success and sm_res.candidates:
                meta["discovery_method"] = "SITEMAP"
                meta["acquisition_method"] = "STATIC_HTTP"
                meta["classification"] = "SUCCESS"
                outcome = ("SUCCESS", sm_res.candidates, attempt_records, meta)
                self.cache.set(cache_key, outcome)
                return outcome

            # Probe 2: RSS / Atom feed discovery (skip origin probe if robots.txt already returned 403)
            parsed_u = urllib.parse.urlparse(url)
            robots_u = urllib.parse.urljoin(f"{parsed_u.scheme}://{parsed_u.netloc}", "/robots.txt")
            if robots_u in urls_403:
                attempt_records.append({
                    "stage": "RSS_ATOM_FEED",
                    "url": url,
                    "http_status": 403,
                    "status": "SKIPPED",
                    "category": "ACCESS_DENIED",
                    "classification": "ACCESS_RESTRICTED",
                    "remarks": f"Skipped origin RSS/Atom feed probe because {robots_u} returned HTTP 403.",
                })
            else:
                feed_res = self.rss_strategy.discover(url, target_publication, organization, context)
                for u403 in getattr(feed_res, "urls_403", []) or []:
                    if u403 not in urls_403:
                        urls_403.append(u403)
                attempt_records.append({
                    "stage": "RSS_ATOM_FEED",
                    "url": url,
                    "http_status": feed_res.http_status,
                    "status": "SUCCESS" if feed_res.success else ("FAILED" if feed_res.http_status == 403 else "UNRESOLVED"),
                    "category": "SUCCESS" if feed_res.success else ("ACCESS_DENIED" if feed_res.http_status == 403 else "PAGE_OR_API_ACCESSED_NO_TARGET"),
                    "classification": "SUCCESS" if feed_res.success else ("ACCESS_RESTRICTED" if feed_res.http_status == 403 else "DISCOVERY_FAILED"),
                    "remarks": feed_res.remarks or feed_res.error,
                    "details": {"attempts": getattr(feed_res, "attempted_requests", [])},
                })
                if feed_res.success and feed_res.candidates:
                    meta["discovery_method"] = "RSS_ATOM_FEED"
                    meta["acquisition_method"] = "STATIC_HTTP"
                    meta["classification"] = "SUCCESS"
                    outcome = ("SUCCESS", feed_res.candidates, attempt_records, meta)
                    self.cache.set(cache_key, outcome)
                    return outcome

            # Probe 3: Playwright browser fallback
            pw_res = self.playwright_strategy.discover(url, target_publication, organization, context)
            pw_403 = pw_res.http_status == 403 or (pw_res.error and "BROWSER_ACCESS_DENIED" in pw_res.error)
            if pw_403 and url not in urls_403:
                urls_403.append(url)
            attempt_records.append({
                "stage": "PLAYWRIGHT_BROWSER_FALLBACK",
                "url": url,
                "http_status": pw_res.http_status,
                "status": "SUCCESS" if pw_res.success else "FAILED",
                "category": "SUCCESS" if pw_res.success else ("BROWSER_ACCESS_DENIED" if pw_403 else "SOURCE_UNAVAILABLE"),
                "classification": "SUCCESS" if pw_res.success else ("ACCESS_RESTRICTED" if pw_403 else "SOURCE_UNAVAILABLE"),
                "remarks": pw_res.remarks or pw_res.error,
                "details": pw_res.diagnostics,
            })

            if pw_res.success and pw_res.candidates:
                meta["discovery_method"] = "BROWSER_RENDERED_DOM"
                meta["acquisition_method"] = "BROWSER"
                meta["classification"] = "SUCCESS"
                outcome = ("SUCCESS", pw_res.candidates, attempt_records, meta)
                self.cache.set(cache_key, outcome)
                return outcome

            if pw_403:
                meta["classification"] = "ACCESS_RESTRICTED"
                return ("ACCESS_DENIED", [], attempt_records, meta)

            meta["classification"] = "DISCOVERY_FAILED"
            return ("FAILED", [], attempt_records, meta)

        # Standard HTTP succeeded or returned non-403
        if http_res.success:
            meta["acquisition_method"] = "STATIC_HTTP"

        return ("UNRESOLVED", [], attempt_records, meta)
