"""Shared automated acquisition strategy runner and structured diagnostics.

Provides an exception-isolated, reusable execution loop for automated
acquisition strategies so that:
- Every applicable strategy runs inside its own exception boundary.
- Cancellation and process-shutdown exceptions propagate immediately.
- Expected and unexpected strategy failures are recorded with structured
  diagnostics without terminating remaining automated strategies.
- Non-applicable or disabled strategies are recorded as SKIPPED / NOT_APPLICABLE.
- A strategy is only considered successful when it yields a validated artifact.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple, Union

from utils.cancellation import check_cancelled
from utils.exceptions import AccessDeniedError, MonitoringCancelledError, RateLimitedError, SSLCertificateVerificationFailure
from utils.ssl_helper import is_ssl_certificate_verification_error

logger = logging.getLogger(__name__)

# Exceptions that must NEVER be swallowed by a strategy boundary
CANCELLATION_EXCEPTIONS = (
    KeyboardInterrupt,
    SystemExit,
    asyncio.CancelledError,
    concurrent.futures.CancelledError,
    MonitoringCancelledError,
)

StrategyStatus = Literal["SUCCESS", "FAILED", "SKIPPED", "NOT_APPLICABLE"]


def sanitize_error_message(msg: Optional[str], max_len: int = 240) -> str:
    """Return a concise, single-line sanitized error message without secrets."""
    if not msg:
        return ""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(msg)).strip()
    cleaned = re.sub(r"(?i)(api[_-]?key|token|password|secret|authorization)\s*[:=]\s*\S+", r"\1=[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def classify_strategy_failure(
    exc: Optional[BaseException] = None,
    remarks: Optional[str] = None,
    http_status: Optional[int] = None,
    candidates_found: int = 0,
    candidates_accepted: int = 0,
) -> str:
    """Classify a strategy failure into a canonical failure category."""
    err_str = f"{exc or ''} {remarks or ''}".lower()

    if http_status in (401, 403) or isinstance(exc, AccessDeniedError) or any(
        k in err_str
        for k in (
            "access_denied",
            "access_restricted",
            "browser_access_denied",
            "403",
            "forbidden",
            "access denied",
        )
    ):
        return "ACCESS_RESTRICTED"

    if (
        isinstance(exc, SSLCertificateVerificationFailure)
        or is_ssl_certificate_verification_error(exc)
        or any(
            k in err_str
            for k in (
                "ssl_certificate_failure",
                "certificate verify failed",
                "unable to get local issuer certificate",
                "sslcertverificationerror",
                "err_cert_",
            )
        )
    ):
        return "SSL_CERTIFICATE_FAILURE"

    if http_status == 429 or isinstance(exc, RateLimitedError) or "429" in err_str or "too many requests" in err_str:
        return "RATE_LIMITED"

    if http_status == 404 or "404" in err_str or "not found" in err_str:
        return "NOT_FOUND"

    if any(
        k in err_str
        for k in (
            "timeout",
            "timed out",
            "readtimeout",
            "connecttimeout",
        )
    ):
        return "TIMEOUT"

    if any(
        k in err_str
        for k in (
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
        )
    ):
        return "BROWSER_LAUNCH_FAILURE"

    if (http_status and http_status >= 500) or any(
        k in err_str
        for k in (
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
        )
    ):
        return "SOURCE_UNAVAILABLE"

    if any(
        k in err_str
        for k in (
            "invalid_artifact",
            "validation failed",
            "artifact validation",
            "html instead of pdf",
            "invalid pdf",
            "empty bytes",
            "empty document",
            "corrupt",
        )
    ):
        return "INVALID_ARTIFACT"

    if "download_failed" in err_str or "download failed" in err_str or "document_download_failed" in err_str:
        return "DOWNLOAD_FAILED"

    if any(
        k in err_str
        for k in (
            "parser",
            "jsondecodeerror",
            "xmlsyntaxerror",
            "parse error",
            "beautifulsoup",
            "malformed",
        )
    ):
        return "PARSER_ERROR"

    if any(
        k in err_str
        for k in (
            "schema",
            "api_schema",
            "unexpected payload",
            "missing key",
        )
    ):
        return "API_SCHEMA_MISMATCH"

    if candidates_found > 0 and candidates_accepted == 0:
        return "CANDIDATES_UNCONFIDENT"

    if any(
        k in err_str
        for k in (
            "no matching candidate",
            "no candidate",
            "section_not_found",
            "target_not_found",
            "no relevant publication",
            "discovery did not yield candidate",
            "no_publications_found",
            "no_relevant_publication",
        )
    ):
        return "NO_MATCHING_CANDIDATE"

    return "TECHNICAL_FAILURE"


@dataclass
class StrategyAttemptRecord:
    """Structured diagnostic record for a single automated strategy attempt."""

    strategy_name: str
    execution_order: int
    status: StrategyStatus
    started_at: str
    finished_at: str
    duration_ms: int
    failure_category: Optional[str] = None
    exception_type: Optional[str] = None
    error_message: Optional[str] = None
    candidate_discovered: bool = False
    artifact_acquired: bool = False
    validation_passed: bool = False
    http_status: Optional[int] = None
    url: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_name": self.strategy_name,
            "method": self.strategy_name,
            "execution_order": self.execution_order,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "category": self.failure_category or self.status,
            "classification": self.failure_category or self.status,
            "failure_category": self.failure_category,
            "exception_type": self.exception_type,
            "error_message": self.error_message,
            "remarks": self.error_message or "",
            "candidate_discovered": self.candidate_discovered,
            "artifact_acquired": self.artifact_acquired,
            "validation_passed": self.validation_passed,
            "http_status": self.http_status,
            "url": self.url,
            "details": dict(self.details),
        }

    def format_summary_line(self) -> str:
        """Render a concise one-line summary for diagnostics."""
        label = self.strategy_name.ljust(22)
        if self.status == "SUCCESS":
            detail = self.error_message or "valid artifact acquired"
            return f"{self.execution_order}. {label} SUCCESS - {detail}"
        if self.status in ("SKIPPED", "NOT_APPLICABLE"):
            detail = self.error_message or "not applicable"
            return f"{self.execution_order}. {label} {self.status} - {detail}"
        detail = self.error_message or self.failure_category or "failed"
        return f"{self.execution_order}. {label} FAILED - {detail}"


@dataclass
class AutomatedStrategyOutcome:
    """Return value from a single strategy execution callback."""

    succeeded: bool = False
    artifact: Any = None
    candidate_discovered: bool = False
    artifact_acquired: bool = False
    validation_passed: bool = False
    failure_category: Optional[str] = None
    error_message: Optional[str] = None
    http_status: Optional[int] = None
    url: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)
    halt_pipeline: bool = False  # e.g., HTTP 429 rate-limit respect


@dataclass
class AutomatedStrategySpec:
    """Definition of a single automated acquisition strategy."""

    name: str
    execute: Callable[[], AutomatedStrategyOutcome]
    is_applicable: Callable[[], Tuple[bool, str]] = lambda: (True, "")
    not_applicable_status: Literal["SKIPPED", "NOT_APPLICABLE"] = "SKIPPED"


@dataclass
class AutomatedPipelineResult:
    """Consolidated result of running all applicable automated strategies."""

    success: bool
    winning_strategy: Optional[str] = None
    artifact: Any = None
    attempts: List[StrategyAttemptRecord] = field(default_factory=list)
    halted_reason: Optional[str] = None

    def format_summary(self, interactive_status: str = "NOT_REQUIRED") -> str:
        lines = ["Automated acquisition:"]
        for att in self.attempts:
            lines.append(att.format_summary_line())
        final = "SUCCESS" if self.success else "AUTOMATED_EXHAUSTED"
        lines.append("")
        lines.append(f"Interactive browser: {interactive_status}")
        lines.append(f"Final result: {final}")
        return "\n".join(lines)

    def to_diagnostics_list(self) -> List[Dict[str, Any]]:
        return [a.to_dict() for a in self.attempts]


class AutomatedStrategyRunner:
    """Runs an ordered list of automated strategies with independent exception isolation."""

    def __init__(self, context_label: str = "") -> None:
        self.context_label = context_label

    def run(self, strategies: List[AutomatedStrategySpec]) -> AutomatedPipelineResult:
        attempts: List[StrategyAttemptRecord] = []

        for order, spec in enumerate(strategies, start=1):
            check_cancelled(f"strategy:{spec.name}")
            started_dt = datetime.now(timezone.utc)
            started_iso = started_dt.isoformat()
            t0 = time.perf_counter()

            # 1. Applicability check inside its own guard
            try:
                applicable, skip_reason = spec.is_applicable()
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as app_exc:
                finished_iso = datetime.now(timezone.utc).isoformat()
                dur_ms = int((time.perf_counter() - t0) * 1000)
                attempts.append(
                    StrategyAttemptRecord(
                        strategy_name=spec.name,
                        execution_order=order,
                        status="FAILED",
                        started_at=started_iso,
                        finished_at=finished_iso,
                        duration_ms=dur_ms,
                        failure_category=classify_strategy_failure(exc=app_exc),
                        exception_type=type(app_exc).__name__,
                        error_message=sanitize_error_message(str(app_exc)),
                    )
                )
                continue

            if not applicable:
                finished_iso = datetime.now(timezone.utc).isoformat()
                attempts.append(
                    StrategyAttemptRecord(
                        strategy_name=spec.name,
                        execution_order=order,
                        status=spec.not_applicable_status,
                        started_at=started_iso,
                        finished_at=finished_iso,
                        duration_ms=0,
                        error_message=sanitize_error_message(skip_reason or "not applicable"),
                    )
                )
                continue

            # 2. Execute strategy in its own exception boundary
            try:
                outcome = spec.execute()
                dur_ms = int((time.perf_counter() - t0) * 1000)
                finished_iso = datetime.now(timezone.utc).isoformat()

                if outcome is None:
                    attempts.append(
                        StrategyAttemptRecord(
                            strategy_name=spec.name,
                            execution_order=order,
                            status="FAILED",
                            started_at=started_iso,
                            finished_at=finished_iso,
                            duration_ms=dur_ms,
                            failure_category="NO_MATCHING_CANDIDATE",
                            error_message="No candidate or artifact found",
                        )
                    )
                    continue

                if outcome.succeeded and outcome.validation_passed and outcome.artifact is not None:
                    attempts.append(
                        StrategyAttemptRecord(
                            strategy_name=spec.name,
                            execution_order=order,
                            status="SUCCESS",
                            started_at=started_iso,
                            finished_at=finished_iso,
                            duration_ms=dur_ms,
                            error_message=sanitize_error_message(outcome.error_message or "valid artifact acquired"),
                            candidate_discovered=outcome.candidate_discovered,
                            artifact_acquired=outcome.artifact_acquired,
                            validation_passed=True,
                            http_status=outcome.http_status,
                            url=outcome.url,
                            details=outcome.details,
                        )
                    )
                    return AutomatedPipelineResult(
                        success=True,
                        winning_strategy=spec.name,
                        artifact=outcome.artifact,
                        attempts=attempts,
                    )

                fail_cat = outcome.failure_category or classify_strategy_failure(
                    remarks=outcome.error_message,
                    http_status=outcome.http_status,
                )
                attempts.append(
                    StrategyAttemptRecord(
                        strategy_name=spec.name,
                        execution_order=order,
                        status="FAILED",
                        started_at=started_iso,
                        finished_at=finished_iso,
                        duration_ms=dur_ms,
                        failure_category=fail_cat,
                        error_message=sanitize_error_message(outcome.error_message or "Artifact validation failed"),
                        candidate_discovered=outcome.candidate_discovered,
                        artifact_acquired=outcome.artifact_acquired,
                        validation_passed=outcome.validation_passed,
                        http_status=outcome.http_status,
                        url=outcome.url,
                        details=outcome.details,
                    )
                )
                if outcome.halt_pipeline:
                    return AutomatedPipelineResult(
                        success=False,
                        attempts=attempts,
                        halted_reason=outcome.error_message,
                    )

            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                finished_iso = datetime.now(timezone.utc).isoformat()
                fail_cat = classify_strategy_failure(
                    exc=exc,
                    http_status=getattr(exc, "status_code", None),
                )
                logger.warning(
                    "Automated strategy [%s] (%s) raised %s: %s",
                    spec.name,
                    self.context_label or "acquisition",
                    type(exc).__name__,
                    sanitize_error_message(str(exc)),
                )
                attempts.append(
                    StrategyAttemptRecord(
                        strategy_name=spec.name,
                        execution_order=order,
                        status="FAILED",
                        started_at=started_iso,
                        finished_at=finished_iso,
                        duration_ms=dur_ms,
                        failure_category=fail_cat,
                        exception_type=type(exc).__name__,
                        error_message=sanitize_error_message(str(exc)),
                        http_status=getattr(exc, "status_code", None),
                        url=getattr(exc, "url", None),
                    )
                )
                continue

        return AutomatedPipelineResult(success=False, attempts=attempts)


async def run_async_strategies(
    strategies: List[Tuple[str, Callable[[], Tuple[bool, str]], Callable[[], Awaitable[AutomatedStrategyOutcome]]]],
    context_label: str = "",
) -> AutomatedPipelineResult:
    """Async counterpart to AutomatedStrategyRunner for async strategy pipelines."""
    attempts: List[StrategyAttemptRecord] = []
    for order, (name, is_app, exec_coro) in enumerate(strategies, start=1):
        started_iso = datetime.now(timezone.utc).isoformat()
        t0 = time.perf_counter()
        try:
            applicable, skip_reason = is_app()
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as app_exc:
            attempts.append(
                StrategyAttemptRecord(
                    strategy_name=name,
                    execution_order=order,
                    status="FAILED",
                    started_at=started_iso,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    failure_category=classify_strategy_failure(exc=app_exc),
                    exception_type=type(app_exc).__name__,
                    error_message=sanitize_error_message(str(app_exc)),
                )
            )
            continue

        if not applicable:
            attempts.append(
                StrategyAttemptRecord(
                    strategy_name=name,
                    execution_order=order,
                    status="SKIPPED",
                    started_at=started_iso,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                    duration_ms=0,
                    error_message=sanitize_error_message(skip_reason or "not applicable"),
                )
            )
            continue

        try:
            outcome = await exec_coro()
            dur_ms = int((time.perf_counter() - t0) * 1000)
            finished_iso = datetime.now(timezone.utc).isoformat()
            if outcome and outcome.succeeded and outcome.validation_passed and outcome.artifact is not None:
                attempts.append(
                    StrategyAttemptRecord(
                        strategy_name=name,
                        execution_order=order,
                        status="SUCCESS",
                        started_at=started_iso,
                        finished_at=finished_iso,
                        duration_ms=dur_ms,
                        error_message=sanitize_error_message(outcome.error_message or "valid artifact acquired"),
                        candidate_discovered=outcome.candidate_discovered,
                        artifact_acquired=outcome.artifact_acquired,
                        validation_passed=True,
                        http_status=outcome.http_status,
                        url=outcome.url,
                        details=outcome.details,
                    )
                )
                return AutomatedPipelineResult(
                    success=True,
                    winning_strategy=name,
                    artifact=outcome.artifact,
                    attempts=attempts,
                )
            attempts.append(
                StrategyAttemptRecord(
                    strategy_name=name,
                    execution_order=order,
                    status="FAILED",
                    started_at=started_iso,
                    finished_at=finished_iso,
                    duration_ms=dur_ms,
                    failure_category=(outcome.failure_category if outcome else None) or "NO_MATCHING_CANDIDATE",
                    error_message=sanitize_error_message(
                        (outcome.error_message if outcome else None) or "No candidate or artifact found"
                    ),
                    candidate_discovered=outcome.candidate_discovered if outcome else False,
                    artifact_acquired=outcome.artifact_acquired if outcome else False,
                    validation_passed=outcome.validation_passed if outcome else False,
                    http_status=outcome.http_status if outcome else None,
                    url=outcome.url if outcome else None,
                    details=outcome.details if outcome else {},
                )
            )
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            logger.warning(
                "Async automated strategy [%s] (%s) raised %s: %s",
                name,
                context_label or "acquisition",
                type(exc).__name__,
                sanitize_error_message(str(exc)),
            )
            attempts.append(
                StrategyAttemptRecord(
                    strategy_name=name,
                    execution_order=order,
                    status="FAILED",
                    started_at=started_iso,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                    duration_ms=dur_ms,
                    failure_category=classify_strategy_failure(exc=exc, http_status=getattr(exc, "status_code", None)),
                    exception_type=type(exc).__name__,
                    error_message=sanitize_error_message(str(exc)),
                    http_status=getattr(exc, "status_code", None),
                    url=getattr(exc, "url", None),
                )
            )
    return AutomatedPipelineResult(success=False, attempts=attempts)
