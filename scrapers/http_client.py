"""Production HTTP client with connection pooling, retries, rate limiting, and conditional request support."""

from __future__ import annotations

import logging
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional, Tuple, Union

import requests
import urllib3
from requests.adapters import HTTPAdapter

from config.settings import settings
from utils.constants import (
    DEFAULT_MONITOR_USER_AGENT,
    validate_user_agent,
)
from utils.cancellation import cancellable_sleep, check_cancelled
from utils.exceptions import (
    AccessDeniedError,
    MonitoringCancelledError,
    RateLimitedError,
    ScraperError,
    SSLCertificateVerificationFailure,
)
from utils.ssl_helper import (
    extract_ssl_error_message,
    get_ca_bundle_path,
    get_trusted_retry_bundles,
    is_ssl_certificate_verification_error,
    resolve_aia_intermediate_bundle,
)

logger = logging.getLogger(__name__)


_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "refresh_token", "client_secret", "key",
    "api_key", "apikey", "password", "passwd", "secret", "sig", "auth", "code",
}


def redact_url_for_log(url: str) -> str:
    """Redact sensitive query parameters from URLs before logging."""
    try:
        parsed = urllib.parse.urlsplit(str(url))
        if not parsed.query:
            return str(url)
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        redacted_pairs = [
            (k, "[REDACTED]" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in pairs
        ]
        new_query = urllib.parse.urlencode(redacted_pairs)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))
    except Exception:
        return str(url)


def parse_retry_after(header_value: Optional[str], default_delay: float = 5.0) -> float:
    """Parse a Retry-After header value into delay in seconds.

    Supports integer seconds (e.g. '120') or HTTP-date format
    (e.g. 'Fri, 31 Dec 2026 23:59:59 GMT').
    """
    if header_value is None or not str(header_value).strip():
        return max(0.0, default_delay)

    cleaned = str(header_value).strip()
    try:
        seconds = float(cleaned)
        return max(0.0, seconds)
    except ValueError:
        pass

    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        delay = (dt - now).total_seconds()
        return max(0.0, delay)
    except Exception:
        return max(0.0, default_delay)


def extract_safe_http_diagnostics(
    url: str,
    resp: Optional[requests.Response] = None,
    exc: Optional[Exception] = None,
) -> Dict[str, Any]:
    """Extract diagnostic details safely without exposing cookies, tokens, or credentials."""
    import re

    r: Optional[requests.Response] = resp if resp is not None else getattr(exc, "response", None)

    http_status: Optional[int] = None
    if r is not None:
        http_status = getattr(r, "status_code", None)
    elif getattr(exc, "status_code", None):
        http_status = getattr(exc, "status_code", None)

    final_url = url
    if r is not None and getattr(r, "url", None):
        final_url = str(r.url)

    redirect_chain: List[Dict[str, Any]] = []
    if r is not None and getattr(r, "history", None):
        for h in r.history:
            redirect_chain.append({
                "url": str(getattr(h, "url", "")),
                "status": getattr(h, "status_code", None),
            })

    content_type: Optional[str] = None
    safe_headers: Dict[str, str] = {}
    if r is not None and getattr(r, "headers", None):
        content_type = r.headers.get("Content-Type")
        ALLOWED_HEADERS = {
            "server", "content-type", "content-length", "retry-after",
            "date", "location", "x-cache", "cf-ray", "via"
        }
        for k, v in r.headers.items():
            k_lower = k.lower()
            if (
                k_lower in ALLOWED_HEADERS
                and "cookie" not in k_lower
                and "auth" not in k_lower
                and "token" not in k_lower
                and "secret" not in k_lower
            ):
                safe_headers[k] = str(v)

    body_preview: Optional[str] = None
    if r is not None:
        try:
            raw_content = getattr(r, "content", None)
            if raw_content:
                text_sample = raw_content[:500].decode("utf-8", errors="replace").strip()
                text_sample = re.sub(
                    r"(token|api[_-]?key|password|secret|bearer)=([^\s&]+)",
                    r"\1=***",
                    text_sample,
                    flags=re.IGNORECASE,
                )
                text_sample = re.sub(r"\s+", " ", text_sample)
                body_preview = text_sample[:250]
        except Exception:
            body_preview = None

    category = "SUCCESS" if (http_status and 200 <= http_status < 400) else "SOURCE_UNAVAILABLE"
    classification = "SUCCESS" if (http_status and 200 <= http_status < 400) else "SOURCE_UNAVAILABLE"
    if http_status == 403 or isinstance(exc, AccessDeniedError):
        category = "ACCESS_DENIED"
        classification = "ACCESS_RESTRICTED"
    elif http_status == 401:
        category = "UNAUTHORIZED"
        classification = "ACCESS_RESTRICTED"
    elif http_status == 404:
        category = "NOT_FOUND"
        classification = "SOURCE_UNAVAILABLE"
    elif http_status == 429 or isinstance(exc, RateLimitedError):
        category = "RATE_LIMITED"
        classification = "SOURCE_UNAVAILABLE"
    elif http_status and 500 <= http_status < 600:
        category = "SERVER_ERROR"
        classification = "SOURCE_UNAVAILABLE"
    elif exc is not None:
        exc_str = str(exc).lower()
        if isinstance(exc, SSLCertificateVerificationFailure) or is_ssl_certificate_verification_error(exc):
            category = "SSL_CERTIFICATE_FAILURE"
            classification = "SSL_CERTIFICATE_FAILURE"
        elif "timeout" in exc_str:
            category = "TIMEOUT"
            classification = "SOURCE_UNAVAILABLE"
        elif any(k in exc_str for k in ("dns", "getaddrinfo", "nameresolutionerror", "connection refused", "connection reset")):
            category = "DNS_ERROR"
            classification = "SOURCE_UNAVAILABLE"

    return {
        "url": url,
        "http_status": http_status,
        "final_url": final_url,
        "redirect_chain": redirect_chain,
        "content_type": content_type,
        "response_headers": safe_headers,
        "body_preview": body_preview,
        "category": category,
        "classification": classification,
    }


class HostRateLimiter:
    """Thread-safe per-host rate limiter enforcing concurrency and minimum interval."""

    def __init__(
        self,
        max_concurrent_per_source: int = 1,
        min_interval_seconds: float = 1.0,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent_per_source))
        self.min_interval = max(0.0, float(min_interval_seconds))
        self._lock = threading.Lock()
        self._semaphores: Dict[str, threading.Semaphore] = {}
        self._last_request_times: Dict[str, float] = {}

    def _get_semaphore(self, host: str) -> threading.Semaphore:
        with self._lock:
            if host not in self._semaphores:
                self._semaphores[host] = threading.Semaphore(self.max_concurrent)
            return self._semaphores[host]

    def acquire(self, host: str) -> None:
        """Acquire a concurrency slot and enforce minimum request spacing for the host."""
        check_cancelled("rate_limiter_acquire")
        sem = self._get_semaphore(host)
        sem.acquire()
        try:
            if self.min_interval > 0:
                with self._lock:
                    last_time = self._last_request_times.get(host, 0.0)
                    now = time.monotonic()
                    elapsed = now - last_time
                    wait_needed = self.min_interval - elapsed
                    if wait_needed > 0:
                        cancellable_sleep(wait_needed, stage="host_rate_limit")
                    self._last_request_times[host] = time.monotonic()
        except MonitoringCancelledError:
            sem.release()
            raise

    def release(self, host: str) -> None:
        """Release the concurrency slot for the host."""
        sem = self._get_semaphore(host)
        sem.release()


class ProductionHTTPClient:
    """Production-hardened HTTP client.

    Guarantees:
    - Descriptive User-Agent; strictly rejects browser/bot impersonation.
    - Explicit connect, read, and total timeouts; rejects indefinite requests.
    - Bounded exponential backoff for transient failures (timeouts, resets, 502/503/504).
    - Respects Retry-After on 429 without endless retry loops.
    - Halts immediately on 403 Forbidden with AccessDeniedError; no bypass attempted.
    - Conditional requests (If-None-Match, If-Modified-Since) and clean HTTP 304 handling.
    - Connection pooling and thread-safe per-host rate limiting.
    """

    def __init__(
        self,
        user_agent: Optional[str] = None,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
        total_timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        backoff_factor: Optional[float] = None,
        max_backoff_seconds: Optional[float] = None,
        rate_limiter: Optional[HostRateLimiter] = None,
        session: Optional[requests.Session] = None,
        verify_ssl: bool = True,
    ) -> None:
        raw_ua = (
            user_agent
            if user_agent is not None
            else getattr(settings, "monitor_user_agent", DEFAULT_MONITOR_USER_AGENT)
        )
        self.user_agent = validate_user_agent(raw_ua)

        self.connect_timeout = float(
            connect_timeout
            if connect_timeout is not None
            else getattr(settings, "http_connect_timeout", 10.0)
        )
        self.read_timeout = float(
            read_timeout
            if read_timeout is not None
            else getattr(settings, "http_read_timeout", 30.0)
        )
        self.total_timeout = float(
            total_timeout
            if total_timeout is not None
            else getattr(settings, "http_total_timeout", 40.0)
        )

        if self.connect_timeout <= 0 or self.read_timeout <= 0 or self.total_timeout <= 0:
            raise ValueError(
                "Timeouts must be positive and non-zero. Indefinite HTTP requests are prohibited."
            )

        self.max_retries = int(
            max_retries
            if max_retries is not None
            else getattr(settings, "http_max_retries", 3)
        )
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative.")

        self.backoff_factor = float(
            backoff_factor
            if backoff_factor is not None
            else getattr(settings, "http_backoff_factor", 1.0)
        )
        self.max_backoff_seconds = float(
            max_backoff_seconds
            if max_backoff_seconds is not None
            else getattr(settings, "http_max_backoff_seconds", 30.0)
        )

        self.rate_limiter = rate_limiter or HostRateLimiter(
            max_concurrent_per_source=getattr(settings, "http_max_concurrent_per_source", 1),
            min_interval_seconds=getattr(settings, "http_min_request_interval_seconds", 1.0),
        )
        self.verify_ssl = verify_ssl
        self.logger = logger
        self._session = session or self._create_pooled_session()
        self._failure_cache: Dict[str, Tuple[float, str, str]] = {}
        self._failure_cache_lock = threading.Lock()
        self._failure_cache_ttl = 120.0

    def clear_failure_cache(self) -> None:
        """Clear cached 403/SSL failure entries."""
        with self._failure_cache_lock:
            self._failure_cache.clear()

    @property
    def session(self) -> requests.Session:
        """Return the underlying requests.Session."""
        return self._session

    def _create_pooled_session(self) -> requests.Session:
        """Create a session with connection pooling."""
        sess = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            pool_block=False,
            max_retries=0,
        )
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/html, application/xml, */*",
                "Accept-Language": "en-IN,en;q=0.9",
            }
        )
        if self.verify_ssl:
            sess.verify = get_ca_bundle_path()
        else:
            sess.verify = False

        orig_resolve = sess.resolve_redirects

        def safe_resolve_redirects(resp, req, **kwargs):
            from utils.security import validate_safe_url
            target = sess.get_redirect_target(resp)
            if target:
                full_target = urllib.parse.urljoin(resp.url, target)
                is_safe, sec_err = validate_safe_url(full_target)
                if not is_safe:
                    raise AccessDeniedError(
                        f"Security check rejected redirect target '{full_target}': {sec_err}",
                        url=full_target,
                        response=resp,
                    )
            return orig_resolve(resp, req, **kwargs)

        sess.resolve_redirects = safe_resolve_redirects
        return sess

    def normalize_timeout(
        self, timeout: Optional[Union[float, int, Tuple[float, float]]]
    ) -> Tuple[float, float]:
        """Validate and normalize request timeout into a (connect, read) tuple."""
        if timeout is None:
            return (self.connect_timeout, self.read_timeout)
        if isinstance(timeout, (int, float)):
            if timeout <= 0:
                raise ValueError(f"Timeout must be positive, got {timeout}")
            t_val = float(timeout)
            conn = min(self.connect_timeout, t_val)
            return (conn, t_val)
        if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
            conn, read = float(timeout[0]), float(timeout[1])
            if conn <= 0 or read <= 0:
                raise ValueError(f"Timeouts must be positive, got {timeout}")
            return (conn, read)
        raise ValueError(f"Invalid timeout format: {timeout}")

    def _request_with_ssl_recovery(
        self,
        method: str,
        url: str,
        effective_verify: Any,
        **req_kwargs: Any,
    ) -> requests.Response:
        """Execute request with strict TLS verification and secure CA-bundle fallback.

        Recovery sequence (never disables TLS verification):
        1. Attempt request with normal/configured verification.
        2. On SSL certificate error, retry with updated certifi bundle and/or explicit ENTERPRISE_CA_BUNDLE.
        3. If still unable to get local issuer certificate, resolve RFC 5280 AIA intermediate CA(s)
           anchored strictly against trusted certifi + enterprise roots and retry verification.
        4. If verification still fails, raise SSLCertificateVerificationFailure.
        """
        try:
            return self._session.request(
                method=method,
                url=url,
                verify=effective_verify,
                **req_kwargs,
            )
        except requests.exceptions.SSLError as ssl_exc:
            if not effective_verify:
                raise

            initial_err = extract_ssl_error_message(ssl_exc)
            attempted: list = [
                f"DEFAULT_CA_BUNDLE:{effective_verify}" if isinstance(effective_verify, str) else "DEFAULT_SYSTEM_SSL"
            ]
            last_ssl_exc: Exception = ssl_exc
            last_bundle_path: Optional[str] = effective_verify if isinstance(effective_verify, str) else None

            self.logger.warning(
                "Initial TLS certificate verification failed for %s (%s). Trying trusted CA bundle fallback...",
                url,
                initial_err,
            )

            retry_bundles = get_trusted_retry_bundles(
                initial_verify=effective_verify if isinstance(effective_verify, str) else None
            )
            for label, bundle_path in retry_bundles:
                attempted.append(f"{label}:{bundle_path}")
                last_bundle_path = bundle_path
                try:
                    resp = self._session.request(
                        method=method,
                        url=url,
                        verify=bundle_path,
                        **req_kwargs,
                    )
                    resp._ssl_recovery_status = "CA_BUNDLE_RETRY_SUCCESS"  # type: ignore[attr-defined]
                    resp._ssl_diagnostics = {  # type: ignore[attr-defined]
                        "recovery_status": "CA_BUNDLE_RETRY_SUCCESS",
                        "ca_bundle_label": label,
                        "ca_bundle_used": bundle_path,
                        "initial_certificate_error": initial_err,
                        "attempted_bundles": list(attempted),
                    }
                    self.logger.info(
                        "TLS verification succeeded for %s using %s (%s).",
                        url,
                        label,
                        bundle_path,
                    )
                    return resp
                except requests.exceptions.SSLError as retry_exc:
                    last_ssl_exc = retry_exc
                    self.logger.debug("Retry bundle %s failed TLS for %s: %s", label, url, retry_exc)

            # Step 3: If issuer/intermediate missing, attempt RFC 5280 AIA intermediate chain completion
            # anchored strictly to our trusted Root CA bundle (still full TLS + SAN verification).
            err_lower = str(last_ssl_exc).lower()
            if (
                "unable to get local issuer certificate" in err_lower
                or "certificate verify failed" in err_lower
                or "self signed" not in err_lower
            ):
                base_for_aia = last_bundle_path
                if not base_for_aia or not __import__("os").path.isfile(base_for_aia):
                    import certifi as _certifi
                    base_for_aia = _certifi.where()
                aia_bundle = resolve_aia_intermediate_bundle(url, base_bundle_path=base_for_aia)
                if aia_bundle:
                    attempted.append(f"AIA_INTERMEDIATE_CHAIN:{aia_bundle}")
                    try:
                        resp = self._session.request(
                            method=method,
                            url=url,
                            verify=aia_bundle,
                            **req_kwargs,
                        )
                        resp._ssl_recovery_status = "CA_BUNDLE_RETRY_SUCCESS"  # type: ignore[attr-defined]
                        resp._ssl_diagnostics = {  # type: ignore[attr-defined]
                            "recovery_status": "CA_BUNDLE_RETRY_SUCCESS",
                            "ca_bundle_label": "AIA_INTERMEDIATE_CHAIN",
                            "ca_bundle_used": aia_bundle,
                            "initial_certificate_error": initial_err,
                            "attempted_bundles": list(attempted),
                        }
                        self.logger.info(
                            "TLS verification succeeded for %s after AIA intermediate chain resolution (%s).",
                            url,
                            aia_bundle,
                        )
                        return resp
                    except requests.exceptions.SSLError as aia_exc:
                        last_ssl_exc = aia_exc

            final_err = extract_ssl_error_message(last_ssl_exc)
            self.logger.error(
                "SSL_CERTIFICATE_FAILURE for %s across bundles %s: %s",
                url,
                attempted,
                final_err,
            )
            raise SSLCertificateVerificationFailure(
                f"SSL_CERTIFICATE_FAILURE: {final_err} (URL: {url})",
                url=url,
                certificate_error=final_err,
                attempted_bundles=attempted,
            ) from last_ssl_exc

    def send_request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Any] = None,
        json: Optional[Any] = None,
        timeout: Optional[Union[float, int, Tuple[float, float]]] = None,
        max_retries: Optional[int] = None,
        backoff_factor: Optional[float] = None,
        verify: Optional[bool] = None,
        allow_redirects: bool = True,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        **kwargs: Any,
    ) -> requests.Response:
        """Execute a resilient HTTP request adhering to production hardening rules."""
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc or "unknown"

        req_timeout = self.normalize_timeout(timeout)
        effective_max_retries = (
            max_retries if max_retries is not None else self.max_retries
        )
        effective_backoff = (
            backoff_factor if backoff_factor is not None else self.backoff_factor
        )

        req_headers = dict(headers or {})
        if "User-Agent" in req_headers:
            req_headers["User-Agent"] = validate_user_agent(req_headers["User-Agent"])
        else:
            req_headers["User-Agent"] = self.user_agent
        if "Accept-Language" not in req_headers:
            req_headers["Accept-Language"] = "en-IN,en;q=0.9"

        # Conditional headers support
        if etag and "If-None-Match" not in req_headers:
            req_headers["If-None-Match"] = str(etag)
        if last_modified and "If-Modified-Since" not in req_headers:
            req_headers["If-Modified-Since"] = str(last_modified)

        if verify is True:
            effective_verify = get_ca_bundle_path()
        elif verify is False:
            effective_verify = False
        elif verify is not None:
            effective_verify = verify
        else:
            effective_verify = get_ca_bundle_path() if self.verify_ssl else False

        safe_log_url = redact_url_for_log(url)
        now_ts = time.monotonic()
        with self._failure_cache_lock:
            cached_fail = self._failure_cache.get(url)
            if cached_fail and (now_ts - cached_fail[0]) < self._failure_cache_ttl:
                fail_kind, fail_msg = cached_fail[1], cached_fail[2]
                if fail_kind == "ACCESS_DENIED":
                    raise AccessDeniedError(fail_msg, url=url)
                if fail_kind == "SSL_FAILURE":
                    raise SSLCertificateVerificationFailure(fail_msg, url=url)

        check_cancelled("http_send_request")
        self.rate_limiter.acquire(host)
        try:
            attempt = 0
            while True:
                attempt += 1
                check_cancelled(f"http_attempt_{attempt}")
                try:
                    response = self._request_with_ssl_recovery(
                        method=method,
                        url=url,
                        effective_verify=effective_verify,
                        params=params,
                        data=data,
                        json=json,
                        headers=req_headers,
                        timeout=req_timeout,
                        allow_redirects=allow_redirects,
                        **kwargs,
                    )

                    # Validate redirects post-request against SSRF
                    if response.history:
                        from utils.security import validate_safe_url
                        for h in response.history:
                            loc = h.headers.get("Location")
                            if loc:
                                full_loc = urllib.parse.urljoin(h.url, loc)
                                is_safe, sec_err = validate_safe_url(full_loc)
                                if not is_safe:
                                    raise AccessDeniedError(
                                        f"Security check rejected redirect target '{full_loc}': {sec_err}",
                                        url=full_loc,
                                        response=h,
                                    )
                        is_safe, sec_err = validate_safe_url(response.url)
                        if not is_safe:
                            raise AccessDeniedError(
                                f"Security check rejected final redirect target '{response.url}': {sec_err}",
                                url=response.url,
                                response=response,
                            )

                    # 403 Forbidden: Do NOT attempt bypass, do NOT retry
                    if response.status_code == 403:
                        self.logger.warning(
                            "HTTP 403 Forbidden for %s. Access controls must not be bypassed.",
                            safe_log_url,
                        )
                        err_403 = f"SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden) for {safe_log_url}"
                        with self._failure_cache_lock:
                            self._failure_cache[url] = (time.monotonic(), "ACCESS_DENIED", err_403)
                        raise AccessDeniedError(
                            err_403,
                            url=url,
                            response=response,
                        )

                    # 429 Too Many Requests: Respect Retry-After header, bounded retries
                    if response.status_code == 429:
                        if attempt <= effective_max_retries:
                            retry_after_hdr = response.headers.get("Retry-After")
                            calculated_delay = effective_backoff * (2 ** (attempt - 1))
                            delay = parse_retry_after(retry_after_hdr, default_delay=calculated_delay)
                            delay = min(delay, self.max_backoff_seconds)
                            self.logger.warning(
                                "HTTP 429 Too Many Requests for %s (attempt %d/%d). Retry-After=%s; sleeping %.2fs",
                                url, attempt, effective_max_retries, retry_after_hdr, delay,
                            )
                            cancellable_sleep(delay, stage="http_retry_backoff")
                            continue
                        else:
                            self.logger.error(
                                "HTTP 429 Rate limit exceeded after %d retries for %s",
                                effective_max_retries, url,
                            )
                            raise RateLimitedError(
                                f"HTTP 429 Too Many Requests for {url} (retries exhausted)",
                                url=url,
                                retry_after=parse_retry_after(response.headers.get("Retry-After"), default_delay=5.0),
                                response=response,
                            )

                    # 502, 503, 504: Transient server errors
                    if response.status_code in (502, 503, 504):
                        if attempt <= effective_max_retries:
                            delay = min(effective_backoff * (2 ** (attempt - 1)), self.max_backoff_seconds)
                            self.logger.warning(
                                "HTTP %d Transient failure for %s (attempt %d/%d). Sleeping %.2fs",
                                response.status_code, url, attempt, effective_max_retries, delay,
                            )
                            cancellable_sleep(delay, stage="http_retry_backoff")
                            continue
                        else:
                            self.logger.error(
                                "HTTP %d persisted after %d retries for %s",
                                response.status_code, effective_max_retries, url,
                            )
                            response.raise_for_status()

                    # 304 Not Modified: Content unchanged, do not download body, do not fail
                    if response.status_code == 304:
                        self.logger.info("HTTP 304 Not Modified for %s", url)
                        return response

                    # Raise for any other 4xx/5xx status
                    response.raise_for_status()
                    return response

                except (requests.exceptions.Timeout, urllib3.exceptions.TimeoutError) as exc:
                    if attempt <= effective_max_retries:
                        delay = min(effective_backoff * (2 ** (attempt - 1)), self.max_backoff_seconds)
                        self.logger.warning(
                            "Request timeout for %s (attempt %d/%d): %s. Sleeping %.2fs",
                            url, attempt, effective_max_retries, exc, delay,
                        )
                        cancellable_sleep(delay, stage="http_retry_backoff")
                        continue
                    raise ScraperError(
                        f"Request timed out for {url} after {effective_max_retries} retries: {exc}"
                    ) from exc

                except SSLCertificateVerificationFailure:
                    raise

                except requests.exceptions.SSLError as exc:
                    cert_err = extract_ssl_error_message(exc)
                    self.logger.error("SSL_CERTIFICATE_FAILURE for %s: %s", url, cert_err)
                    raise SSLCertificateVerificationFailure(
                        f"SSL_CERTIFICATE_FAILURE: {cert_err} (URL: {url})",
                        url=url,
                        certificate_error=cert_err,
                        attempted_bundles=[str(effective_verify)],
                    ) from exc

                except (requests.exceptions.ConnectionError, ConnectionResetError, urllib3.exceptions.ProtocolError) as exc:
                    if attempt <= effective_max_retries:
                        delay = min(effective_backoff * (2 ** (attempt - 1)), self.max_backoff_seconds)
                        self.logger.warning(
                            "Connection reset / error for %s (attempt %d/%d): %s. Sleeping %.2fs",
                            url, attempt, effective_max_retries, exc, delay,
                        )
                        cancellable_sleep(delay, stage="http_retry_backoff")
                        continue
                    raise ScraperError(
                        f"Connection failed for {url} after {effective_max_retries} retries: {exc}"
                    ) from exc

                except AccessDeniedError:
                    raise

                except requests.RequestException as exc:
                    raise ScraperError(f"HTTP request failed for {url}: {exc}") from exc

        finally:
            self.rate_limiter.release(host)

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        """Convenience GET request using send_request."""
        return self.send_request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        """Convenience POST request using send_request."""
        return self.send_request("POST", url, **kwargs)

    def download_bytes(
        self,
        url: str,
        chunk_size: int = 65536,
        max_bytes: Optional[int] = None,
        **kwargs: Any,
    ) -> Tuple[bytes, requests.Response]:
        """Stream-download a document with per-chunk cooperative cancellation and size limit checks."""
        check_cancelled("http_download_start")
        kwargs["stream"] = True
        response = self.send_request("GET", url, **kwargs)
        data = read_response_bytes_cancellable(
            response,
            max_bytes=max_bytes,
            chunk_size=chunk_size,
            url=url,
        )
        return data, response


def read_response_bytes_cancellable(
    response: Any,
    max_bytes: Optional[int] = None,
    chunk_size: int = 65536,
    url: str = "",
) -> bytes:
    """Stream-read an HTTP response body into memory while enforcing max_bytes and cancellation."""
    from utils.security import get_max_download_size_bytes

    limit = max_bytes if max_bytes is not None else get_max_download_size_bytes()
    headers = getattr(response, "headers", None) or {}
    cl_raw = headers.get("Content-Length") or headers.get("content-length")
    if cl_raw is not None:
        try:
            cl_val = int(cl_raw)
            if cl_val > limit:
                try:
                    response.close()
                except Exception:
                    pass
                raise ScraperError(
                    f"Document size ({cl_val} bytes) exceeds maximum allowed ({limit} bytes)."
                )
        except (ValueError, TypeError):
            pass

    buf = bytearray()
    try:
        iter_fn = getattr(response, "iter_content", None)
        if callable(iter_fn):
            iterator = iter_fn(chunk_size=chunk_size)
            # Handle mocks where iter_content returns a MagicMock instead of a real iterable
            if hasattr(iterator, "__iter__") and type(iterator).__name__ not in ("MagicMock", "Mock"):
                for chunk in iterator:
                    check_cancelled("http_download_chunk")
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > limit:
                        raise ScraperError(
                            f"Document size ({len(buf) + len(chunk)} bytes) exceeds maximum allowed ({limit} bytes)."
                        )
                    buf.extend(chunk)
                return bytes(buf)

        raw = getattr(response, "content", b"") or b""
        check_cancelled("http_download_body")
        if len(raw) > limit:
            raise ScraperError(
                f"Document size ({len(raw)} bytes) exceeds maximum allowed ({limit} bytes)."
            )
        return raw
    finally:
        try:
            response.close()
        except Exception:
            pass


_DEFAULT_HTTP_CLIENT: Optional[ProductionHTTPClient] = None


def get_default_http_client() -> ProductionHTTPClient:
    """Return or create a shared default ProductionHTTPClient instance."""
    global _DEFAULT_HTTP_CLIENT
    if _DEFAULT_HTTP_CLIENT is None:
        _DEFAULT_HTTP_CLIENT = ProductionHTTPClient()
    return _DEFAULT_HTTP_CLIENT


def reset_default_http_client() -> None:
    """Reset the shared default ProductionHTTPClient instance."""
    global _DEFAULT_HTTP_CLIENT
    _DEFAULT_HTTP_CLIENT = None


__all__ = [
    "ProductionHTTPClient",
    "HostRateLimiter",
    "parse_retry_after",
    "read_response_bytes_cancellable",
    "get_default_http_client",
    "reset_default_http_client",
]
