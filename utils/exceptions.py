"""Custom exception classes for the RBI monitoring application."""

from __future__ import annotations

from typing import Any, Optional


class ScraperError(Exception):
    """Raised when a scraper operation fails."""


class DatabaseError(Exception):
    """Raised when a database operation fails."""


class NotificationError(Exception):
    """Raised when a notification operation fails."""


class ComparisonError(Exception):
    """Raised when metadata comparison fails."""


class ConfigurationError(Exception):
    """Raised when configuration is invalid or missing."""


class MonitoringCancelledError(Exception):
    """Raised when a background monitoring run is cooperatively cancelled."""


class AccessDeniedError(ScraperError):
    """Raised when an HTTP 403 Forbidden is encountered. Access controls must not be bypassed."""

    def __init__(
        self,
        message: str = "Access denied (403 Forbidden). Access controls will not be bypassed.",
        url: str = "",
        response: Optional[Any] = None,
        status_code: int = 403,
        **kwargs: Any,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code
        self.response = response


class RateLimitedError(ScraperError):
    """Raised when an HTTP 429 Too Many Requests is encountered."""

    def __init__(
        self,
        message: str = "Rate limited (429 Too Many Requests).",
        url: str = "",
        retry_after: Optional[float] = None,
        response: Optional[Any] = None,
        status_code: int = 429,
        **kwargs: Any,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code
        self.retry_after = retry_after
        self.response = response


class SSLCertificateVerificationFailure(ScraperError):
    """Raised when strict TLS certificate verification fails across all trusted CA bundles."""

    def __init__(
        self,
        message: str = "SSL_CERTIFICATE_FAILURE: TLS certificate verification failed.",
        url: str = "",
        certificate_error: str = "",
        attempted_bundles: Optional[Any] = None,
        classification: str = "SSL_CERTIFICATE_FAILURE",
        **kwargs: Any,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.certificate_error = certificate_error or message
        self.attempted_bundles = list(attempted_bundles or [])
        self.classification = classification


__all__ = [
    "ScraperError",
    "DatabaseError",
    "NotificationError",
    "ComparisonError",
    "ConfigurationError",
    "MonitoringCancelledError",
    "AccessDeniedError",
    "RateLimitedError",
    "SSLCertificateVerificationFailure",
]
