"""Canonical request identity representation and run-scoped acquisition response cache.

This module provides:
1. Deterministic URL, parameter, body, and header normalization for HTTP requests.
2. Canonical AcquisitionRequestKey supporting exact request-level identity (not just domain).
3. AcquisitionResponse and thread-safe, run-scoped AcquisitionResponseCache.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union
from urllib.parse import parse_qsl, unquote, urlparse, urlunparse

from utils.exceptions import ConfigurationError
from utils.helpers import calculate_sha256, now_utc

logger = logging.getLogger(__name__)

# Standard transient headers that should be excluded from request identity
TRANSIENT_HEADERS: Set[str] = {
    "user-agent",
    "date",
    "timestamp",
    "x-request-id",
    "x-correlation-id",
    "cache-control",
    "pragma",
    "if-modified-since",
    "if-none-match",
    "host",
    "connection",
    "content-length",
    "accept-encoding",
}


def normalize_url(url: str) -> str:
    """Normalize a URL string to canonical form for request identity comparison.

    Rules:
    - Strip leading/trailing whitespace.
    - Lowercase scheme and netloc/hostname.
    - Remove default ports (80 for http, 443 for https).
    - Collapse duplicate redundant slashes in path (preserving single leading slash).
    - Empty path defaults to '/'.
    - Remove fragment.
    - Query string is removed from the base URL (query parameters are parsed separately).
    """
    if not url or not isinstance(url, str):
        return ""

    cleaned = url.strip()
    parsed = urlparse(cleaned)

    scheme = parsed.scheme.lower() if parsed.scheme else "http"
    netloc = parsed.netloc.lower()

    # Remove standard ports
    if ":" in netloc:
        host, port_str = netloc.rsplit(":", 1)
        if (scheme == "http" and port_str == "80") or (scheme == "https" and port_str == "443"):
            netloc = host

    # Normalize path: collapse redundant slashes
    path = parsed.path or "/"
    path = re.sub(r"/{2,}", "/", path)
    if not path.startswith("/"):
        path = "/" + path

    # Strip query and fragment from the normalized base URL
    return urlunparse((scheme, netloc, path, "", "", ""))


def canonicalize_parameters(
    params: Optional[Any] = None,
    url_query: Optional[str] = None,
) -> Tuple[Tuple[str, str], ...]:
    """Parse, merge, and canonicalize query/API parameters into deterministically sorted tuples.

    Handles dict, JSON string, query string (e.g. 'a=1&b=2'), or list of pairs.
    Sorts tuples alphabetically by key, then by value.
    """
    pairs: List[Tuple[str, str]] = []

    # 1. Parse parameters from url query string if present
    if url_query:
        parsed_qsl = parse_qsl(url_query, keep_blank_values=True)
        for k, v in parsed_qsl:
            pairs.append((str(k).strip(), str(v).strip()))

    # 2. Parse explicit parameters
    if params:
        if isinstance(params, dict):
            for k, v in params.items():
                pairs.append((str(k).strip(), str(v).strip()))
        elif isinstance(params, (list, tuple)):
            for item in params:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    pairs.append((str(item[0]).strip(), str(item[1]).strip()))
                elif isinstance(item, str):
                    pairs.append((item.strip(), ""))
        elif isinstance(params, str):
            raw_str = params.strip()
            if raw_str.startswith("{") and raw_str.endswith("}"):
                try:
                    parsed_json = json.loads(raw_str)
                    if isinstance(parsed_json, dict):
                        for k, v in parsed_json.items():
                            pairs.append((str(k).strip(), str(v).strip()))
                except Exception:
                    pairs.append((raw_str, ""))
            else:
                lines = re.split(r"[&\n]+", raw_str)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        pairs.append((k.strip(), v.strip()))
                    elif ":" in line:
                        k, v = line.split(":", 1)
                        pairs.append((k.strip(), v.strip()))
                    else:
                        pairs.append((line, ""))

    # Deduplicate / sort deterministically
    return tuple(sorted(pairs, key=lambda x: (x[0], x[1])))


def canonicalize_body(body: Optional[Any] = None) -> str:
    """Canonicalize request body into a deterministic string representation.

    JSON payloads are normalized with sorted keys and no unnecessary whitespace.
    """
    if body is None:
        return ""

    if isinstance(body, dict):
        return json.dumps(body, sort_keys=True, separators=(",", ":"))

    if isinstance(body, (list, tuple)):
        return json.dumps(body, sort_keys=True, separators=(",", ":"))

    if isinstance(body, bytes):
        try:
            decoded = body.decode("utf-8").strip()
            if (decoded.startswith("{") and decoded.endswith("}")) or (
                decoded.startswith("[") and decoded.endswith("]")
            ):
                try:
                    obj = json.loads(decoded)
                    return json.dumps(obj, sort_keys=True, separators=(",", ":"))
                except Exception:
                    pass
            return decoded
        except UnicodeDecodeError:
            return calculate_sha256(body)

    if isinstance(body, str):
        stripped = body.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                obj = json.loads(stripped)
                return json.dumps(obj, sort_keys=True, separators=(",", ":"))
            except Exception:
                pass
        return stripped

    return str(body).strip()


def canonicalize_headers(headers: Optional[Dict[str, str]] = None) -> Tuple[Tuple[str, str], ...]:
    """Canonicalize relevant HTTP headers (excluding transient headers)."""
    if not headers:
        return ()

    relevant: List[Tuple[str, str]] = []
    for k, v in headers.items():
        norm_key = str(k).lower().strip()
        if norm_key in TRANSIENT_HEADERS:
            continue
        relevant.append((norm_key, str(v).strip()))

    return tuple(sorted(relevant, key=lambda x: (x[0], x[1])))


@dataclass(frozen=True)
class AcquisitionRequestKey:
    """Deterministic request-level identity for HBS table acquisitions.

    Accounts for:
    - HTTP method (e.g. GET, POST)
    - Normalized base URL
    - Canonical query/API parameters
    - Canonical request body
    - Relevant canonical request headers
    - Optional authentication context
    """

    method: str
    normalized_url: str
    params: Tuple[Tuple[str, str], ...] = ()
    body: str = ""
    headers: Tuple[Tuple[str, str], ...] = ()
    auth_context: Optional[str] = None

    def canonical_string(self) -> str:
        """Return deterministic canonical string representation."""
        params_str = "&".join(f"{k}={v}" for k, v in self.params)
        headers_str = ";".join(f"{k}:{v}" for k, v in self.headers)
        auth_str = self.auth_context or ""
        return f"{self.method}|{self.normalized_url}|{params_str}|{self.body}|{headers_str}|{auth_str}"

    def request_hash(self) -> str:
        """Return SHA-256 hash of the canonical request string."""
        return calculate_sha256(self.canonical_string().encode("utf-8"))

    def __str__(self) -> str:
        parts = [f"{self.method} {self.normalized_url}"]
        if self.params:
            parts.append("?" + "&".join(f"{k}={v}" for k, v in self.params))
        if self.body:
            snippet = self.body[:40] + "..." if len(self.body) > 40 else self.body
            parts.append(f" [body:{snippet}]")
        return "".join(parts)


def compute_request_key(
    table: Optional[Any] = None,
    source: Optional[Any] = None,
    endpoint_url: Optional[str] = None,
    method: Optional[str] = None,
    params: Optional[Any] = None,
    body: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    auth_context: Optional[str] = None,
) -> AcquisitionRequestKey:
    """Compute an authoritative AcquisitionRequestKey for a table, source, or explicit request parameters."""
    target_url = endpoint_url
    req_method = method or "GET"
    req_params = params
    req_body = body
    req_headers = headers or {}
    req_auth = auth_context

    if table is not None or source is not None:
        # Import lazily to avoid circular dependency
        from scrapers.source_access import resolve_acquisition_plan

        plan = resolve_acquisition_plan(table=table, source=source, endpoint_url=endpoint_url)

        if plan.acquisition_method == "CONFIGURATION_ERROR" and not endpoint_url:
            err_msg = plan.error_message or "CONFIGURATION_ERROR"
            return AcquisitionRequestKey(
                method="CONFIGURATION_ERROR",
                normalized_url=err_msg,
                params=(),
                body="",
                headers=(),
                auth_context=None,
            )

        if endpoint_url:
            target_url = endpoint_url
            if method:
                req_method = method
            elif plan.acquisition_method == "API" and endpoint_url == plan.official_api_endpoint:
                req_method = getattr(table, "http_method", None) or "GET"
            else:
                req_method = "GET"
        elif plan.acquisition_method == "API":
            target_url = plan.endpoint
            req_method = getattr(table, "http_method", None) or method or "GET"
        else:
            # SCRAPER mode
            target_url = plan.scraper_target_url or plan.endpoint
            req_method = method or "GET"

        if (not endpoint_url and plan.acquisition_method == "API") or (
            endpoint_url and plan.official_api_endpoint and endpoint_url == plan.official_api_endpoint
        ):
            if req_params is None:
                req_params = getattr(table, "api_parameters", None) or (
                    getattr(source, "api_parameters", None) if source else None
                )
            if req_body is None:
                req_body = getattr(table, "api_payload", None) or getattr(table, "request_body", None)
            if not req_headers:
                table_headers = getattr(table, "api_headers", None)
                if isinstance(table_headers, dict):
                    req_headers = table_headers
                elif isinstance(table_headers, str) and table_headers.strip().startswith("{"):
                    try:
                        req_headers = json.loads(table_headers)
                    except Exception:
                        pass
        elif endpoint_url and endpoint_url != plan.official_api_endpoint:
            if params is None and table is not None:
                req_params = (
                    table.get_dashboard_parameters()
                    if hasattr(table, "get_dashboard_parameters")
                    else getattr(table, "dashboard_parameters", None)
                ) or getattr(table, "api_parameters", None)
            if body is None:
                req_body = None

    if not target_url:
        return AcquisitionRequestKey(
            method="INVALID",
            normalized_url="",
            params=(),
            body="",
            headers=(),
            auth_context=None,
        )

    # Extract query component from target_url
    parsed = urlparse(target_url.strip())
    norm_url = normalize_url(target_url)
    canon_params = canonicalize_parameters(params=req_params, url_query=parsed.query)
    canon_body = canonicalize_body(req_body)
    canon_headers = canonicalize_headers(req_headers)

    return AcquisitionRequestKey(
        method=req_method.upper(),
        normalized_url=norm_url,
        params=canon_params,
        body=canon_body,
        headers=canon_headers,
        auth_context=req_auth,
    )


@dataclass
class AcquisitionResponse:
    """Encapsulates the response of an HTTP acquisition for reuse across grouped tables."""

    raw_content: Optional[bytes]
    http_status: int = 200
    headers: Dict[str, str] = field(default_factory=dict)
    response_time_ms: int = 0
    url: str = ""
    error_message: Optional[str] = None
    is_success: bool = True
    fetched_at: datetime = field(default_factory=now_utc)
    origin_consumer_id: Optional[str] = None
    consumed_consumer_ids: set[str] = field(default_factory=set)

    def can_consume(self, consumer_id: Optional[str] = None) -> bool:
        """Return True if consumer has not already produced or consumed this acquisition response."""
        if not consumer_id:
            return True
        if self.origin_consumer_id is not None and self.origin_consumer_id == consumer_id:
            return False
        if consumer_id in self.consumed_consumer_ids:
            return False
        return True

    def record_consumed(self, consumer_id: Optional[str] = None) -> None:
        """Record that the given consumer has consumed this response."""
        if consumer_id:
            self.consumed_consumer_ids.add(consumer_id)


class AcquisitionResponseCache:
    """Run-scoped, thread-safe cache for same-request acquisition responses.

    Ensures that identical HTTP acquisitions within the same monitoring cycle
    are executed exactly once and shared among relevant tables.
    """

    def __init__(self, run_id: Optional[str] = None, run_date: Optional[date] = None) -> None:
        self._lock = threading.RLock()
        self._entries: Dict[str, AcquisitionResponse] = {}
        self._run_id = run_id
        self._run_date = run_date

    @property
    def run_id(self) -> Optional[str]:
        return self._run_id

    @property
    def run_date(self) -> Optional[date]:
        return self._run_date

    def _normalize_key(self, key: Union[str, AcquisitionRequestKey]) -> str:
        if isinstance(key, AcquisitionRequestKey):
            return key.canonical_string()
        return str(key).strip()

    def get(
        self,
        key: Union[str, AcquisitionRequestKey],
        default: Optional[Any] = None,
    ) -> Optional[Any]:
        """Retrieve cached AcquisitionResponse by key or canonical string."""
        k = self._normalize_key(key)
        with self._lock:
            return self._entries.get(k, default)

    def get_raw_content(self, key: Union[str, AcquisitionRequestKey]) -> Optional[bytes]:
        """Retrieve raw response bytes if available and successful."""
        resp = self.get(key)
        if resp and isinstance(resp, AcquisitionResponse) and resp.is_success:
            return resp.raw_content
        if isinstance(resp, bytes):
            return resp
        return None

    def set_response(
        self,
        key: Union[str, AcquisitionRequestKey],
        response: AcquisitionResponse,
    ) -> None:
        """Store an AcquisitionResponse in the cache."""
        k = self._normalize_key(key)
        with self._lock:
            self._entries[k] = response

    def set_success(
        self,
        key: Union[str, AcquisitionRequestKey],
        raw_content: bytes,
        http_status: int = 200,
        headers: Optional[Dict[str, str]] = None,
        response_time_ms: int = 0,
        url: str = "",
        origin_consumer_id: Optional[str] = None,
    ) -> AcquisitionResponse:
        """Store a successful acquisition response in the cache."""
        resp = AcquisitionResponse(
            raw_content=raw_content,
            http_status=http_status,
            headers=headers or {},
            response_time_ms=response_time_ms,
            url=url,
            is_success=True,
            error_message=None,
            origin_consumer_id=origin_consumer_id,
        )
        self.set_response(key, resp)
        return resp

    def set_failure(
        self,
        key: Union[str, AcquisitionRequestKey],
        error_message: str,
        http_status: Optional[int] = None,
        url: str = "",
        origin_consumer_id: Optional[str] = None,
    ) -> AcquisitionResponse:
        """Store a failed acquisition outcome in the cache."""
        resp = AcquisitionResponse(
            raw_content=None,
            http_status=http_status or 500,
            headers={},
            response_time_ms=0,
            url=url,
            is_success=False,
            error_message=error_message,
            origin_consumer_id=origin_consumer_id,
        )
        self.set_response(key, resp)
        return resp

    def clear(self) -> None:
        """Clear all cached responses."""
        with self._lock:
            self._entries.clear()

    def start_run(self, run_id: Optional[str] = None, run_date: Optional[date] = None) -> None:
        """Start or switch to a new monitoring run, clearing cache if run ID or date differs."""
        with self._lock:
            if run_id != self._run_id or run_date != self._run_date:
                self._entries.clear()
                self._run_id = run_id
                self._run_date = run_date

    def __contains__(self, key: Union[str, AcquisitionRequestKey]) -> bool:
        k = self._normalize_key(key)
        with self._lock:
            return k in self._entries

    def __getitem__(self, key: Union[str, AcquisitionRequestKey]) -> AcquisitionResponse:
        k = self._normalize_key(key)
        with self._lock:
            return self._entries[k]

    def __setitem__(
        self,
        key: Union[str, AcquisitionRequestKey],
        val: Union[AcquisitionResponse, bytes],
    ) -> None:
        if isinstance(val, AcquisitionResponse):
            self.set_response(key, val)
        elif isinstance(val, bytes):
            self.set_success(key, raw_content=val)
        else:
            raise TypeError(f"Expected AcquisitionResponse or bytes, got {type(val)}")

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter(list(self._entries.keys()))


__all__ = [
    "AcquisitionRequestKey",
    "AcquisitionResponse",
    "AcquisitionResponseCache",
    "canonicalize_body",
    "canonicalize_headers",
    "canonicalize_parameters",
    "compute_request_key",
    "normalize_url",
]
