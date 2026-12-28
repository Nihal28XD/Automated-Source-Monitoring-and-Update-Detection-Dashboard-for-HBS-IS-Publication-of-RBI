"""Hybrid source access manager providing API-first acquisition with scraping fallback.

This module resolves whether a source should be accessed via an official API or fallback
scraper (HTML, PDF, Excel, CSV) and executes the acquisition pipeline deterministically.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from database.models import AccessMethod, APIStatus, PublicationType, Source
from config.settings import settings
from scrapers.acquisition_group import (
    AcquisitionRequestKey,
    AcquisitionResponse,
    AcquisitionResponseCache,
    compute_request_key,
)
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.http_client import ProductionHTTPClient
from scrapers.scraper_factory import ScraperFactory
from scrapers.language_resolver import get_language_resolver, resolve_to_english
import requests
from utils.constants import DEFAULT_MONITOR_USER_AGENT
from services.automated_strategy_runner import CANCELLATION_EXCEPTIONS
from utils.exceptions import AccessDeniedError, ConfigurationError, ScraperError

logger = logging.getLogger(__name__)


def _resolve_final_access_method(scraper: Any, metadata: Optional[PublicationMetadata], fallback_method: str) -> str:
    """Accurately resolve the final access method used, guarding against mock objects and string wrappers."""
    for candidate in [
        getattr(scraper, "successful_acquisition_method", None),
        getattr(metadata, "discovery_method", None),
        getattr(metadata, "acquisition_mode", None),
    ]:
        if isinstance(candidate, str) and candidate.strip() and not type(candidate).__name__.endswith("Mock"):
            cleaned = candidate.strip().upper()
            if cleaned == "AUTO_DETECT_FAILED":
                return "AUTO_DETECT_FAILED"
            elif cleaned in ("DISCOVERY_ADAPTER", "HTML_SECTION_LINK", "DIRECT_URL"):
                disc_m = str(getattr(metadata, "discovery_method", "") or "").upper()
                return "API" if "API" in disc_m else "HTML"
            elif cleaned in ("PLAYWRIGHT_BROWSER", "BROWSER_DISCOVERY"):
                return "BROWSER"
            elif cleaned == "AUTO":
                return "HTML"
            return cleaned

    fallback_str = str(fallback_method) if not type(fallback_method).__name__.endswith("Mock") else "HTML"
    if fallback_str.upper() in ("AUTO", "AUTOMATIC"):
        scraper_cls = type(scraper).__name__.lower()
        if "browser" in scraper_cls or "playwright" in scraper_cls:
            return "BROWSER"
        if "api" in scraper_cls:
            return "API"
        if "dash" in scraper_cls:
            return "DASHBOARD"
        return "HTML"
    return fallback_str


@dataclass
class SourceAccessResult:
    """Outcome of accessing a source via API or scraping fallback."""

    metadata: PublicationMetadata
    raw_content: Optional[bytes]
    access_method_used: str
    api_attempted: bool
    api_succeeded: bool
    error_message: Optional[str] = None
    language_status: Optional[str] = None
    language_diagnostics: Optional[Dict[str, Any]] = None

    @property
    def is_language_switch_failed(self) -> bool:
        return self.language_status == "LANGUAGE_SWITCH_FAILED"

    @property
    def success(self) -> bool:
        return self.error_message is None and (
            self.api_succeeded or (self.raw_content is not None or (self.metadata and not (self.metadata.remarks and "failed" in self.metadata.remarks.lower())))
        )

    @property
    def acquisition_method(self) -> str:
        return self.access_method_used


@dataclass
class AcquisitionPlan:
    """Authoritative acquisition plan for an HBS table or source."""

    table_number: str
    table_name: str
    organization: str
    monitoring_endpoint: str
    official_api_endpoint: Optional[str]
    has_api_configured: bool
    should_attempt_api: bool
    effective_access_method: AccessMethod
    scraper_target_url: str
    requires_scraper_fallback: bool
    acquisition_method: str = "SCRAPER"  # "API", "SCRAPER", or "CONFIGURATION_ERROR"
    endpoint: Optional[str] = None
    error_message: Optional[str] = None
    target_type: Optional[Any] = None

    @property
    def access_method(self) -> AccessMethod:
        return self.effective_access_method

    @property
    def primary_method(self) -> str:
        return self.acquisition_method


def resolve_acquisition_plan(
    table: Optional[Any] = None,
    source: Optional[Source] = None,
    endpoint_url: Optional[str] = None,
) -> AcquisitionPlan:
    """Authoritatively resolve acquisition plan and strategy for an HBS table or source.

    STRICT RULES (Task 1):
    For every HBSTable:
    IF table.official_api_endpoint is configured and non-empty:
        acquisition_method = API
        endpoint = table.official_api_endpoint
    ELIF table.monitoring_endpoint_url is configured and non-empty (or explicit endpoint_url):
        acquisition_method = SCRAPER
        endpoint = table.monitoring_endpoint_url (or endpoint_url)
    ELSE:
        acquisition_method = CONFIGURATION_ERROR
        endpoint = None

    FORBIDDEN FALLBACKS:
    - DO NOT inherit Source.api_url
    - DO NOT inherit another table's API
    - DO NOT use a global API or default Census API
    - DO NOT use Source.source_url as an API
    - DO NOT silently fall back to Source.source_url when table monitoring endpoint is missing.
    """
    tbl_num = getattr(table, "table_number", "") if table else ""
    tbl_name = getattr(table, "table_name", "") if table else ""
    org_name = (
        getattr(table, "organization", None)
        or (getattr(source, "organization", None) if source else None)
        or ""
    )

    if table is not None:
        # Table-level resolution
        raw_api = getattr(table, "official_api_endpoint", None) or getattr(table, "api_url", None)
        official_api = raw_api.strip() if (raw_api and isinstance(raw_api, str) and raw_api.strip()) else None

        # Table monitoring endpoint: Do NOT silently fall back to source.source_url!
        raw_endpoint = endpoint_url or getattr(table, "monitoring_endpoint_url", None)
        monitoring_endpoint = str(raw_endpoint).strip() if (raw_endpoint and str(raw_endpoint).strip()) else ""
        from scrapers.discovery import is_latest_target as _is_latest_tgt
        _tbl_website = (getattr(table, "website_url", None) or "").strip()
        if (
            not endpoint_url
            and _is_latest_tgt(getattr(table, "publication_target", None))
            and _tbl_website
            and any(monitoring_endpoint.lower().split("?")[0].endswith(ext) for ext in (".pdf", ".xlsx", ".xls", ".csv", ".zip"))
        ):
            monitoring_endpoint = _tbl_website

        # Access method
        access_method = getattr(table, "access_method", AccessMethod.AUTO)
        if isinstance(access_method, str):
            for m in AccessMethod:
                if m.value.upper() == access_method.upper() or m.name.upper() == access_method.upper():
                    access_method = m
                    break
            else:
                access_method = AccessMethod.AUTO
        elif access_method is None:
            access_method = AccessMethod.AUTO

        tbl_pub_type = getattr(table, "publication_type", None)
        if (
            access_method == AccessMethod.PUBLICATION_LISTING
            or str(access_method).upper() == "PUBLICATION_LISTING"
            or tbl_pub_type == PublicationType.PUBLICATION_LISTING
            or str(tbl_pub_type).upper() == "PUBLICATION_LISTING"
            or (hasattr(table, "target_type") and table.target_type == "PUBLICATION_LISTING")
        ):
            access_method = AccessMethod.PUBLICATION_LISTING
            allow_api = False
        else:
            allow_api = access_method in (AccessMethod.AUTO, AccessMethod.API)
        tbl_target_type = getattr(table, "target_type", None)
        if not tbl_target_type and source is not None:
            tbl_target_type = getattr(source, "target_type", None)
        if not tbl_target_type:
            if official_api and allow_api:
                tbl_target_type = "API"
            else:
                tbl_target_type = "DOCUMENT"

        if official_api and allow_api:
            # Rule 1: Table has explicit official API configured and access method allows API
            return AcquisitionPlan(
                table_number=tbl_num,
                table_name=tbl_name,
                organization=org_name,
                monitoring_endpoint=monitoring_endpoint,
                official_api_endpoint=official_api,
                has_api_configured=True,
                should_attempt_api=True,
                effective_access_method=AccessMethod.API if access_method == AccessMethod.API else AccessMethod.AUTO,
                scraper_target_url=monitoring_endpoint,
                requires_scraper_fallback=bool(monitoring_endpoint) and access_method != AccessMethod.API,
                acquisition_method="API",
                endpoint=official_api,
                error_message=None,
                target_type=tbl_target_type,
            )
        elif monitoring_endpoint:
            # Rule 2: Table has NO API or access method is scraper-only -> use monitoring endpoint with scraper
            return AcquisitionPlan(
                table_number=tbl_num,
                table_name=tbl_name,
                organization=org_name,
                monitoring_endpoint=monitoring_endpoint,
                official_api_endpoint=None,
                has_api_configured=False,
                should_attempt_api=False,
                effective_access_method=access_method if access_method != AccessMethod.API else AccessMethod.AUTO,
                scraper_target_url=monitoring_endpoint,
                requires_scraper_fallback=False,
                acquisition_method="SCRAPER",
                endpoint=monitoring_endpoint,
                error_message=None,
                target_type=tbl_target_type,
            )
        else:
            # Rule 3: Table has NEITHER API nor monitoring endpoint -> CONFIGURATION_ERROR
            # Do NOT silently fall back to source.source_url!
            err_msg = f"CONFIGURATION_ERROR: Missing monitoring endpoint URL for Table {tbl_num}."
            return AcquisitionPlan(
                table_number=tbl_num,
                table_name=tbl_name,
                organization=org_name,
                monitoring_endpoint="",
                official_api_endpoint=None,
                has_api_configured=False,
                should_attempt_api=False,
                effective_access_method=access_method,
                scraper_target_url="",
                requires_scraper_fallback=False,
                acquisition_method="CONFIGURATION_ERROR",
                endpoint=None,
                error_message=err_msg,
                target_type=tbl_target_type,
            )

    # Legacy source access fallback (when table is not provided)
    if source is not None:
        raw_api = getattr(source, "api_url", None)
        src_api = raw_api.strip() if (raw_api and isinstance(raw_api, str) and raw_api.strip()) else None

        raw_endpoint = endpoint_url or getattr(source, "source_url", None)
        src_url = str(raw_endpoint).strip() if (raw_endpoint and str(raw_endpoint).strip()) else ""

        src_method = getattr(source, "access_method", AccessMethod.AUTO)
        if isinstance(src_method, str):
            for m in AccessMethod:
                if m.value.upper() == src_method.upper() or m.name.upper() == src_method.upper():
                    src_method = m
                    break
            else:
                src_method = AccessMethod.AUTO

        if src_api and src_method in (AccessMethod.API, AccessMethod.AUTO):
            return AcquisitionPlan(
                table_number="",
                table_name="",
                organization=getattr(source, "organization", "") or getattr(source, "source_name", ""),
                monitoring_endpoint=src_url,
                official_api_endpoint=src_api,
                has_api_configured=True,
                should_attempt_api=True,
                effective_access_method=AccessMethod.API,
                scraper_target_url=src_url,
                requires_scraper_fallback=bool(src_url),
                acquisition_method="API",
                endpoint=src_api,
                error_message=None,
            )
        elif src_url:
            return AcquisitionPlan(
                table_number="",
                table_name="",
                organization=getattr(source, "organization", "") or getattr(source, "source_name", ""),
                monitoring_endpoint=src_url,
                official_api_endpoint=None,
                has_api_configured=False,
                should_attempt_api=False,
                effective_access_method=src_method if src_method != AccessMethod.API else AccessMethod.AUTO,
                scraper_target_url=src_url,
                requires_scraper_fallback=False,
                acquisition_method="SCRAPER",
                endpoint=src_url,
                error_message=None,
            )
        else:
            return AcquisitionPlan(
                table_number="",
                table_name="",
                organization=getattr(source, "organization", "") or getattr(source, "source_name", ""),
                monitoring_endpoint="",
                official_api_endpoint=None,
                has_api_configured=False,
                should_attempt_api=False,
                effective_access_method=AccessMethod.AUTO,
                scraper_target_url="",
                requires_scraper_fallback=False,
                acquisition_method="CONFIGURATION_ERROR",
                endpoint=None,
                error_message=f"Missing source URL for source {getattr(source, 'source_name', 'Unknown')}",
            )

    return AcquisitionPlan(
        table_number="",
        table_name="",
        organization="",
        monitoring_endpoint="",
        official_api_endpoint=None,
        has_api_configured=False,
        should_attempt_api=False,
        effective_access_method=AccessMethod.AUTO,
        scraper_target_url="",
        requires_scraper_fallback=False,
        acquisition_method="CONFIGURATION_ERROR",
        endpoint=None,
        error_message="Neither table nor source provided for acquisition resolution.",
    )


resolve_acquisition_endpoint = resolve_acquisition_plan


class SourceAccessManager:
    """Orchestrates API-first data acquisition with scraping fallback and same-site request caching."""

    def __init__(
        self,
        scraper_factory: Optional[ScraperFactory] = None,
        db_session: Optional[Any] = None,
    ) -> None:
        self.scraper_factory = scraper_factory or ScraperFactory()
        self.db_session = db_session
        self.logger = logger
        self._landing_cache: Union[AcquisitionResponseCache, dict[str, bytes]] = AcquisitionResponseCache()
        self._http_clients: dict[Any, ProductionHTTPClient] = {}

    def get_http_client(
        self,
        table: Optional[Any] = None,
        source: Optional[Source] = None,
    ) -> ProductionHTTPClient:
        """Return a dedicated HTTP client with isolated cookies and session per table/source."""
        key = (
            getattr(source, "id", None) or getattr(source, "source_name", None),
            getattr(table, "id", None) or getattr(table, "table_number", None),
        )
        if not hasattr(self, "_http_clients"):
            self._http_clients = {}
        if key not in self._http_clients:
            self._http_clients[key] = ProductionHTTPClient(
                user_agent=getattr(settings, "monitor_user_agent", DEFAULT_MONITOR_USER_AGENT),
                connect_timeout=getattr(settings, "http_connect_timeout", 10.0),
                read_timeout=float(getattr(settings, "request_timeout", 30)),
                total_timeout=getattr(settings, "http_total_timeout", 40.0),
                max_retries=getattr(settings, "max_retries", 3),
                verify_ssl=True,
            )
        return self._http_clients[key]

    def _lookup_cache(
        self,
        cache: Any,
        req_key_str: str,
        endpoint_url: str,
        consumer_id: Optional[str] = None,
    ) -> Optional[Union[AcquisitionResponse, bytes]]:
        if cache is None:
            return None
        item = None
        if hasattr(cache, "get"):
            item = cache.get(req_key_str)
            if item is None and endpoint_url:
                item = cache.get(endpoint_url)
        elif isinstance(cache, dict):
            item = cache.get(req_key_str)
            if item is None and endpoint_url:
                item = cache.get(endpoint_url)

        if item is not None and isinstance(item, AcquisitionResponse) and consumer_id:
            if not item.can_consume(consumer_id):
                return None
            item.record_consumed(consumer_id)
        return item

    def _store_cache_success(
        self,
        cache: Any,
        req_key_str: str,
        endpoint_url: str,
        raw_bytes: bytes,
        http_status: int = 200,
        headers: Optional[dict] = None,
        response_time_ms: int = 0,
        url: str = "",
        origin_consumer_id: Optional[str] = None,
    ) -> None:
        if cache is None:
            return
        if isinstance(cache, AcquisitionResponseCache):
            cache.set_success(
                req_key_str,
                raw_content=raw_bytes,
                http_status=http_status,
                headers=headers or {},
                response_time_ms=response_time_ms,
                url=url or endpoint_url,
                origin_consumer_id=origin_consumer_id,
            )
            if endpoint_url and endpoint_url != req_key_str:
                cache.set_success(
                    endpoint_url,
                    raw_content=raw_bytes,
                    http_status=http_status,
                    headers=headers or {},
                    response_time_ms=response_time_ms,
                    url=url or endpoint_url,
                    origin_consumer_id=origin_consumer_id,
                )
        elif isinstance(cache, dict):
            cache[req_key_str] = raw_bytes
            if endpoint_url:
                cache[endpoint_url] = raw_bytes

    def _store_cache_failure(
        self,
        cache: Any,
        req_key_str: str,
        endpoint_url: str,
        error_message: str,
        http_status: int = 500,
        origin_consumer_id: Optional[str] = None,
    ) -> None:
        if cache is None:
            return
        if isinstance(cache, AcquisitionResponseCache):
            cache.set_failure(
                req_key_str,
                error_message=error_message,
                http_status=http_status,
                url=endpoint_url,
                origin_consumer_id=origin_consumer_id,
            )
            if endpoint_url and endpoint_url != req_key_str:
                cache.set_failure(
                    endpoint_url,
                    error_message=error_message,
                    http_status=http_status,
                    url=endpoint_url,
                    origin_consumer_id=origin_consumer_id,
                )

    def access_source(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        endpoint_url: Optional[str] = None,
        fallback_on_api_error: bool = True,
        previous_metadata: Optional[PublicationMetadata] = None,
        cache: Optional[Union[AcquisitionResponseCache, dict[str, bytes]]] = None,
        table: Optional[Any] = None,
        **extra_kwargs: Any,
    ) -> SourceAccessResult:
        if hbs_table is None and table is not None:
            hbs_table = table
        """Fetch and extract publication metadata using authoritative endpoint resolution and request caching.

        Decision Rules:
        1. Resolve plan via resolve_acquisition_endpoint(table=hbs_table, source=source).
        2. Compute canonical request key for exact request identity.
        3. If plan.should_attempt_api is True:
             Attempt official API endpoint directly.
             If successful -> return API metadata with access_method_used='API'.
             If fails and plan.requires_scraper_fallback -> fall back to scraper on monitoring_endpoint.
        4. Else:
             Execute configured scraper directly on plan.scraper_target_url without attempting API.
        """
        plan = resolve_acquisition_endpoint(table=hbs_table, source=source, endpoint_url=endpoint_url)
        req_key = compute_request_key(table=hbs_table, source=source, endpoint_url=endpoint_url)
        req_key_str = req_key.canonical_string()
        active_cache = cache if cache is not None else self._landing_cache

        entity_name = (
            f"HBS Table {plan.table_number} ({source.source_name})"
            if plan.table_number
            else source.source_name
        )

        consumer_id = None
        if hbs_table:
            tbl_id = getattr(hbs_table, "id", None)
            tbl_num = getattr(hbs_table, "table_number", None)
            consumer_id = f"table:{tbl_id if tbl_id is not None else tbl_num}"
        elif source:
            src_id = getattr(source, "id", None)
            src_name = getattr(source, "source_name", None)
            consumer_id = f"source:{src_id if src_id is not None else src_name}"

        if plan.acquisition_method == "CONFIGURATION_ERROR":
            err_msg = plan.error_message or f"CONFIGURATION_ERROR: Missing monitoring endpoint URL for {entity_name}."
            self.logger.error(err_msg)
            raise ConfigurationError(err_msg)

        # Phase 1: Attempt Official API Access if strictly resolved
        if plan.should_attempt_api and plan.official_api_endpoint:
            self.logger.info(
                "API ATTEMPT: Accessing %s via official API endpoint (%s)...",
                entity_name,
                plan.official_api_endpoint,
            )
            api_endpoint = plan.official_api_endpoint
            api_req_key = compute_request_key(
                table=hbs_table,
                source=source,
                endpoint_url=api_endpoint,
                method=getattr(hbs_table, "http_method", None) or "GET",
                params=getattr(hbs_table, "api_parameters", None),
                body=getattr(hbs_table, "api_payload", None) or getattr(hbs_table, "request_body", None),
            )
            api_key_str = api_req_key.canonical_string()
            skip_api_attempt = False
            try:
                cached_item = self._lookup_cache(active_cache, api_key_str, api_endpoint, consumer_id=consumer_id)
                if cached_item is not None:
                    if isinstance(cached_item, AcquisitionResponse) and not cached_item.is_success:
                        err_msg = cached_item.error_message or "Cached API access failure"
                        if not plan.requires_scraper_fallback or not fallback_on_api_error:
                            meta = PublicationMetadata(
                                source_name=entity_name,
                                remarks=err_msg,
                                http_status=cached_item.http_status,
                            )
                            return SourceAccessResult(
                                metadata=meta,
                                raw_content=None,
                                access_method_used="API",
                                api_attempted=True,
                                api_succeeded=False,
                                error_message=err_msg,
                            )
                        self.logger.info(
                            "Cached API failure detected; transitioning to scraper fallback for %s...",
                            entity_name,
                        )
                        skip_api_attempt = True
                        if hbs_table:
                            hbs_table.api_status = APIStatus.FAILED
                        source.api_status = APIStatus.FAILED
                    else:
                        cached_api_payload = (
                            cached_item.raw_content
                            if isinstance(cached_item, AcquisitionResponse)
                            else cached_item
                        )
                else:
                    cached_api_payload = None

                if not skip_api_attempt:
                    api_kwargs: dict[str, Any] = {
                        "target_url": api_endpoint,
                        "hbs_table": hbs_table,
                    }
                    if cached_api_payload is not None:
                        api_kwargs["landing_content"] = cached_api_payload

                    api_scraper = APIScraper(source, **api_kwargs)
                    if cached_api_payload is not None:
                        raw_bytes = cached_api_payload
                    else:
                        raw_bytes = api_scraper.fetch()
                        if raw_bytes:
                            resp_obj = getattr(api_scraper, "_response", None)
                            status_code = getattr(resp_obj, "status_code", 200)
                            resp_headers = dict(getattr(resp_obj, "headers", {}))
                            resp_url = getattr(resp_obj, "url", api_endpoint)
                            self._store_cache_success(
                                active_cache,
                                api_key_str,
                                api_endpoint,
                                raw_bytes,
                                http_status=status_code,
                                headers=resp_headers,
                                url=resp_url,
                                origin_consumer_id=consumer_id,
                            )

                    metadata = api_scraper.extract_metadata(raw_bytes)
                    doc_bytes = getattr(api_scraper, "_downloaded_document_bytes", None)
                    final_raw_content = doc_bytes if doc_bytes else raw_bytes
                    is_valid = api_scraper.validate(metadata)

                    if is_valid and metadata.file_hash and metadata.publication_title:
                        self.logger.info(
                            "API SUCCESS: Successfully acquired publication metadata via API for %s.",
                            entity_name,
                        )
                        if hbs_table:
                            hbs_table.api_status = APIStatus.VERIFIED
                            hbs_table.api_last_verified_at = datetime.now(timezone.utc)
                        source.api_status = APIStatus.VERIFIED
                        source.api_last_verified_at = datetime.now(timezone.utc)
                        return SourceAccessResult(
                            metadata=metadata,
                            raw_content=final_raw_content,
                            access_method_used="API",
                            api_attempted=True,
                            api_succeeded=True,
                            error_message=None,
                        )
                    else:
                        self.logger.warning(
                            "API INCOMPLETE / VALIDATION FAILED: API response for %s did not yield a valid relevant publication with content (remarks: %s).",
                            entity_name,
                            metadata.remarks,
                        )
                        if hbs_table:
                            hbs_table.api_status = APIStatus.FAILED
                        source.api_status = APIStatus.FAILED

                        if not plan.requires_scraper_fallback or not fallback_on_api_error:
                            err_msg = metadata.remarks or "API response did not contain a valid publication"
                            return SourceAccessResult(
                                metadata=metadata,
                                raw_content=final_raw_content,
                                access_method_used="API",
                                api_attempted=True,
                                api_succeeded=False,
                                error_message=err_msg,
                            )
            except CANCELLATION_EXCEPTIONS:
                raise
            except AccessDeniedError as exc:
                err_msg = str(exc)
                if "SOURCE_UNAVAILABLE/ACCESS_DENIED" not in err_msg:
                    err_msg = f"SOURCE_UNAVAILABLE/ACCESS_DENIED: {exc}"
                self._store_cache_failure(
                    active_cache,
                    api_key_str,
                    api_endpoint,
                    err_msg,
                    http_status=403,
                    origin_consumer_id=consumer_id,
                )
                self.logger.warning(
                    "API ACCESS DENIED (403): Access forbidden for %s (%s). No bypass attempted: %s",
                    entity_name,
                    api_endpoint,
                    err_msg,
                )
                if hbs_table:
                    hbs_table.api_status = APIStatus.FAILED
                source.api_status = APIStatus.FAILED
                if not plan.requires_scraper_fallback or not fallback_on_api_error:
                    meta = PublicationMetadata(source_name=entity_name, http_status=403, remarks=err_msg)
                    return SourceAccessResult(
                        metadata=meta,
                        raw_content=None,
                        access_method_used="API",
                        api_attempted=True,
                        api_succeeded=False,
                        error_message=err_msg,
                    )
                extra_kwargs["initial_http_403_url"] = api_endpoint
            except Exception as exc:
                self._store_cache_failure(
                    active_cache,
                    api_key_str,
                    api_endpoint,
                    str(exc),
                    origin_consumer_id=consumer_id,
                )
                self.logger.warning(
                    "API FAILURE: Official API access failed for %s (%s): %s.",
                    entity_name,
                    api_endpoint,
                    exc,
                )
                if hbs_table:
                    hbs_table.api_status = APIStatus.FAILED
                source.api_status = APIStatus.FAILED

                if not plan.requires_scraper_fallback or not fallback_on_api_error:
                    err_msg = f"API access failed: {exc}"
                    meta = PublicationMetadata(source_name=entity_name, remarks=err_msg)
                    return SourceAccessResult(
                        metadata=meta,
                        raw_content=None,
                        access_method_used="API",
                        api_attempted=True,
                        api_succeeded=False,
                        error_message=err_msg,
                    )

            self.logger.info(
                "FALLBACK TO SCRAPING: Transitioning to scraper fallback for %s...",
                entity_name,
            )

        else:
            if plan.effective_access_method == AccessMethod.API and not plan.has_api_configured:
                err_msg = f"No official API endpoint configured for {entity_name} (access_method=API)."
                self.logger.warning(err_msg)
                meta = PublicationMetadata(source_name=entity_name, remarks=err_msg)
                return SourceAccessResult(
                    metadata=meta,
                    raw_content=None,
                    access_method_used="API",
                    api_attempted=False,
                    api_succeeded=False,
                    error_message=err_msg,
                )

            self.logger.info(
                "No official API configured for %s. Executing scraper directly on %s.",
                entity_name,
                plan.scraper_target_url,
            )

        # Phase 2: Execute Scraper on Resolved Monitoring Endpoint
        scraper_pub_type = (
            getattr(hbs_table, "publication_type", None)
            if hbs_table
            else source.publication_type
        )
        if scraper_pub_type == PublicationType.API or str(scraper_pub_type).upper() == "API":
            if source and source.publication_type and source.publication_type != PublicationType.API:
                scraper_pub_type = source.publication_type
            else:
                scraper_pub_type = PublicationType.AUTO

        if (
            scraper_pub_type in (PublicationType.AUTO, "AUTO", "AUTOMATIC", "AUTO_DETECT")
            or str(scraper_pub_type).upper() == "AUTO"
            or plan.effective_access_method in (AccessMethod.AUTO, "AUTO")
        ):
            scraper_pub_type = PublicationType.AUTO
            method_name = "AUTO"
        elif scraper_pub_type in (PublicationType.DASHBOARD, PublicationType.INTERACTIVE_DASHBOARD):
            scraper_pub_type = PublicationType.DASHBOARD
            method_name = "DASHBOARD"
        elif plan.effective_access_method == AccessMethod.BROWSER or str(plan.effective_access_method).upper() == "BROWSER":
            extra_kwargs["use_browser"] = True
            method_name = "BROWSER"
        elif plan.effective_access_method == AccessMethod.DASHBOARD or str(plan.effective_access_method).upper() == "DASHBOARD":
            scraper_pub_type = PublicationType.DASHBOARD
            method_name = "DASHBOARD"
        elif (
            plan.effective_access_method == AccessMethod.PUBLICATION_LISTING
            or str(plan.effective_access_method).upper() == "PUBLICATION_LISTING"
            or scraper_pub_type == PublicationType.PUBLICATION_LISTING
            or str(scraper_pub_type).upper() == "PUBLICATION_LISTING"
        ):
            scraper_pub_type = PublicationType.PUBLICATION_LISTING
            method_name = "PUBLICATION_LISTING"
        elif plan.effective_access_method in (AccessMethod.HTML, AccessMethod.PDF, AccessMethod.EXCEL, AccessMethod.CSV):
            for pt in PublicationType:
                if pt.value.upper() == plan.effective_access_method.value.upper() or pt.name.upper() == plan.effective_access_method.name.upper():
                    scraper_pub_type = pt
                    break
            if scraper_pub_type and hasattr(scraper_pub_type, "value"):
                method_name = scraper_pub_type.value
            elif scraper_pub_type and str(scraper_pub_type).lower() != "none":
                method_name = str(scraper_pub_type)
            else:
                method_name = "AUTO"
        elif scraper_pub_type and hasattr(scraper_pub_type, "value"):
            method_name = scraper_pub_type.value
        elif scraper_pub_type and str(scraper_pub_type).lower() != "none":
            method_name = str(scraper_pub_type)
        else:
            method_name = "AUTO"

        if method_name == "API":
            method_name = "HTML"

        target_endpoint = plan.scraper_target_url
        is_dash_table = bool(
            scraper_pub_type == PublicationType.DASHBOARD
            or plan.effective_access_method in (AccessMethod.BROWSER, AccessMethod.DASHBOARD)
            or (hbs_table and getattr(hbs_table, "dashboard_parameters", None))
        )
        dash_params = (
            hbs_table.get_dashboard_parameters()
            if (hbs_table and hasattr(hbs_table, "get_dashboard_parameters"))
            else (getattr(hbs_table, "dashboard_parameters", None) if hbs_table else None)
        )

        scraper_req_key = compute_request_key(
            table=hbs_table,
            source=source,
            endpoint_url=target_endpoint,
            method="GET",
            params=dash_params,
        )
        scraper_key_str = scraper_req_key.canonical_string()
        lookup_endpoint = "" if is_dash_table else target_endpoint
        cached_item = self._lookup_cache(active_cache, scraper_key_str, lookup_endpoint, consumer_id=consumer_id)
        if cached_item is not None:
            if isinstance(cached_item, AcquisitionResponse) and not cached_item.is_success:
                err_msg = cached_item.error_message or f"Scraper metadata acquisition failed for '{entity_name}'"
                meta = PublicationMetadata(
                    source_name=source.source_name,
                    remarks=err_msg,
                    http_status=cached_item.http_status,
                )
                return SourceAccessResult(
                    metadata=meta,
                    raw_content=None,
                    access_method_used=method_name,
                    api_attempted=plan.should_attempt_api,
                    api_succeeded=False,
                    error_message=err_msg,
                )
            cached_landing = (
                cached_item.raw_content
                if isinstance(cached_item, AcquisitionResponse)
                else cached_item
            )
        else:
            cached_landing = None

        # Automatic English-First Language Selection (Requirement 1 & 9)
        # Apply to Document/Web acquisition path before dynamic target detection.
        # Skip static HTML pre-flight abort when a browser-capable portal adapter
        # handles JS-driven language switching itself (e.g., PMGSY #langBtn toggle).
        tbl_http_client: Optional[ProductionHTTPClient] = extra_kwargs.get("http_client")
        _adapter_handles_lang = False
        if target_endpoint:
            try:
                from scrapers.adapters import get_discovery_adapter

                _preflight_adapter = get_discovery_adapter(
                    source, hbs_table, target_url=target_endpoint, http_client=tbl_http_client
                )
                _adapter_handles_lang = bool(
                    _preflight_adapter is not None
                    and getattr(_preflight_adapter, "handles_language_switching", False)
                )
            except Exception:
                _adapter_handles_lang = False

        if cached_landing is None and target_endpoint and not _adapter_handles_lang:
            url_clean = target_endpoint.lower().split("?")[0]
            if not url_clean.endswith((".pdf", ".xlsx", ".xls", ".csv", ".zip")):
                pref_lang = getattr(hbs_table, "preferred_language", "English") or getattr(source, "preferred_language", "English") or "English"
                lang_handling = getattr(hbs_table, "language_handling", "AUTO") or getattr(source, "language_handling", "AUTO") or "AUTO"

                if tbl_http_client is None:
                    tbl_http_client = self.get_http_client(hbs_table, source)

                lang_res = resolve_to_english(
                    url=target_endpoint,
                    http_client=tbl_http_client,
                    preferred_language=pref_lang,
                    language_handling=lang_handling,
                    source=source,
                    table=hbs_table,
                )

                if lang_res.status == "ACCESS_RESTRICTED":
                    err_msg = lang_res.error_message or f"SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden) for {target_endpoint}"
                    self._store_cache_failure(
                        active_cache,
                        scraper_key_str,
                        target_endpoint,
                        err_msg,
                        http_status=403,
                        origin_consumer_id=consumer_id,
                    )
                    extra_kwargs["initial_http_403_url"] = target_endpoint

                if lang_res.status == "LANGUAGE_SWITCH_FAILED":
                    err_msg = lang_res.error_message or f"LANGUAGE_SWITCH_FAILED: English language switch failed for '{entity_name}'."
                    self.logger.warning(err_msg)
                    self._store_cache_failure(
                        active_cache,
                        scraper_key_str,
                        target_endpoint,
                        err_msg,
                        http_status=getattr(lang_res.response, "status_code", 200),
                        origin_consumer_id=consumer_id,
                    )
                    meta = PublicationMetadata(
                        source_name=source.source_name,
                        publication_url=target_endpoint,
                        http_status=getattr(lang_res.response, "status_code", 200),
                        remarks=err_msg,
                        raw_metadata={"language_diagnostics": lang_res.diagnostics},
                    )
                    return SourceAccessResult(
                        metadata=meta,
                        raw_content=None,
                        access_method_used=method_name,
                        api_attempted=plan.should_attempt_api,
                        api_succeeded=False,
                        error_message=err_msg,
                        language_status="LANGUAGE_SWITCH_FAILED",
                        language_diagnostics=lang_res.diagnostics,
                    )

                if lang_res.switched and lang_res.content:
                    extra_kwargs["landing_content"] = lang_res.content
                if lang_res.resolved_url:
                    target_endpoint = lang_res.resolved_url

        try:
            kwargs: dict[str, Any] = {
                "target_url": target_endpoint,
                "hbs_table": hbs_table,
                **extra_kwargs,
            }
            if tbl_http_client is not None and "http_client" not in kwargs:
                kwargs["http_client"] = tbl_http_client
            if scraper_pub_type and scraper_pub_type != getattr(source, "publication_type", None):
                kwargs["publication_type"] = scraper_pub_type
            if hbs_table and hasattr(hbs_table, "get_dashboard_parameters"):
                dash_p = hbs_table.get_dashboard_parameters()
                if dash_p:
                    kwargs["dashboard_parameters"] = dash_p
            if hbs_table and hasattr(hbs_table, "get_publication_parameters"):
                pub_p = hbs_table.get_publication_parameters()
                if pub_p:
                    kwargs["publication_parameters"] = pub_p
            if cached_landing is not None:
                kwargs["landing_content"] = cached_landing

            try:
                scraper = self.scraper_factory.get_scraper(source, **kwargs)
            except TypeError:
                try:
                    scraper = self.scraper_factory.get_scraper(
                        source,
                        target_url=target_endpoint,
                        hbs_table=hbs_table,
                    )
                except TypeError:
                    scraper = self.scraper_factory.get_scraper(source)

            from scrapers.auto_scraper import AutoScraper

            scraper.previous_metadata = previous_metadata
            raw_bytes: Optional[bytes] = None
            metadata: Optional[PublicationMetadata] = None
            is_valid = False
            primary_exc: Optional[Exception] = None

            try:
                if cached_landing is not None and not isinstance(scraper, AutoScraper):
                    raw_bytes = cached_landing
                    if isinstance(cached_item, AcquisitionResponse) and cached_item.http_status == 304:
                        resp = requests.Response()
                        resp.status_code = 304
                        resp.headers.update(cached_item.headers)
                        resp.url = cached_item.url or target_endpoint
                        scraper._response = resp
                else:
                    raw_bytes = scraper.fetch()
                    resp_obj = getattr(scraper, "_response", None)
                    if raw_bytes or (resp_obj is not None and getattr(resp_obj, "status_code", None) == 304):
                        status_code = getattr(resp_obj, "status_code", 200)
                        resp_headers = dict(getattr(resp_obj, "headers", {}))
                        resp_url = getattr(resp_obj, "url", target_endpoint)
                        store_endpoint = "" if is_dash_table else target_endpoint

                        # For shared landing page caching across tables, store landing HTML content, never table document bytes (PDF/Excel)
                        landing_to_cache = getattr(scraper, "landing_content", None)
                        if landing_to_cache is None and raw_bytes:
                            is_binary_doc = (
                                raw_bytes.startswith(b"%PDF")
                                or raw_bytes.startswith(b"PK\x03\x04")
                                or raw_bytes.startswith(b"\xd0\xcf\x11\xe0")
                            )
                            if not is_binary_doc:
                                landing_to_cache = raw_bytes

                        if landing_to_cache:
                            self._store_cache_success(
                                active_cache,
                                scraper_key_str,
                                store_endpoint,
                                landing_to_cache,
                                http_status=status_code,
                                headers=resp_headers,
                                url=resp_url,
                                origin_consumer_id=consumer_id,
                            )

                metadata = scraper.extract_metadata(raw_bytes)
                is_valid = scraper.validate(metadata)
            except CANCELLATION_EXCEPTIONS:
                raise
            except AccessDeniedError as p_403:
                primary_exc = p_403
                err_msg_403 = str(p_403)
                if "SOURCE_UNAVAILABLE/ACCESS_DENIED" not in err_msg_403:
                    err_msg_403 = f"SOURCE_UNAVAILABLE/ACCESS_DENIED: {p_403}"
                kwargs["initial_http_403_url"] = target_endpoint
                metadata = PublicationMetadata(
                    source_name=source.source_name,
                    publication_url=target_endpoint,
                    http_status=403,
                    remarks=err_msg_403,
                )
                is_valid = False
                self.logger.warning(
                    "Primary scraper %s got HTTP 403 for %s (%s); continuing with automated fallback strategies.",
                    type(scraper).__name__,
                    entity_name,
                    err_msg_403,
                )
            except Exception as p_err:
                primary_exc = p_err
                metadata = PublicationMetadata(
                    source_name=source.source_name,
                    publication_url=target_endpoint,
                    remarks=str(p_err),
                )
                is_valid = False
                self.logger.warning(
                    "Primary scraper %s raised %s for %s (%s); continuing with automated fallback strategies.",
                    type(scraper).__name__,
                    type(p_err).__name__,
                    entity_name,
                    p_err,
                )

            if not is_valid:
                from scrapers.playwright_scraper import PlaywrightScraper
                from scrapers.dashboard_scraper import DashboardScraper

                is_js_shell_or_unresolved = bool(
                    metadata.remarks
                    and any(
                        k in metadata.remarks
                        for k in [
                            "DYNAMIC_PAGE_UNRESOLVED",
                            "BROWSER_REQUIRED",
                            "SECTION_NOT_FOUND",
                            "DISCOVERY_FAILED",
                            "NO_RELEVANT_PUBLICATION",
                        ]
                    )
                )
                can_fallback_to_auto = not isinstance(scraper, (PlaywrightScraper, DashboardScraper, AutoScraper))

                if can_fallback_to_auto:
                    self.logger.info(
                        "UNIVERSAL FALLBACK: %s on %s did not validate ('%s'). Routing through AutoScraper universal pipeline...",
                        type(scraper).__name__,
                        entity_name,
                        metadata.remarks or "validation failure",
                    )
                    try:
                        auto_scraper = self.scraper_factory.get_scraper(
                            source,
                            publication_type=PublicationType.AUTO,
                            **{k: v for k, v in kwargs.items() if k != "publication_type"},
                        )
                        auto_scraper.previous_metadata = previous_metadata
                        auto_bytes = auto_scraper.fetch()
                        auto_meta = auto_scraper.extract_metadata(auto_bytes)
                        if auto_scraper.validate(auto_meta):
                            raw_bytes = auto_bytes
                            metadata = auto_meta
                            is_valid = True
                            scraper = auto_scraper
                            fallback_method = getattr(auto_scraper, "successful_acquisition_method", None) or "AUTO_FALLBACK"
                            return SourceAccessResult(
                                metadata=metadata,
                                raw_content=raw_bytes,
                                access_method_used=fallback_method,
                                api_attempted=False,
                                api_succeeded=False,
                            )
                    except CANCELLATION_EXCEPTIONS:
                        raise
                    except Exception as auto_fb_err:
                        self.logger.debug("AutoScraper universal fallback failed for %s: %s", entity_name, auto_fb_err)

                if not is_valid and can_fallback_to_auto and getattr(settings, "allow_browser_fallback", True) and is_js_shell_or_unresolved:
                    self.logger.info(
                        "LAYERED FALLBACK TO PLAYWRIGHT: HTTP scraper on %s produced '%s'. Launching Playwright browser fallback...",
                        entity_name,
                        metadata.remarks or "validation failure",
                    )
                    try:
                        pw_kwargs = dict(kwargs)
                        pw_kwargs["use_browser"] = True
                        pw_scraper = self.scraper_factory.get_scraper(source, **pw_kwargs)
                        pw_bytes = pw_scraper.fetch()
                        pw_meta = pw_scraper.extract_metadata(pw_bytes)
                        pw_valid = pw_scraper.validate(pw_meta)

                        if pw_valid and pw_meta.file_hash and pw_meta.publication_title:
                            self.logger.info(
                                "PLAYWRIGHT FALLBACK SUCCESS: Acquired valid publication via browser for %s (%s).",
                                entity_name,
                                pw_meta.publication_title,
                            )
                            return SourceAccessResult(
                                metadata=pw_meta,
                                raw_content=pw_bytes,
                                access_method_used="BROWSER",
                                api_attempted=plan.should_attempt_api,
                                api_succeeded=False,
                                error_message=None,
                            )
                        else:
                            self.logger.warning(
                                "PLAYWRIGHT FALLBACK FAILED for %s: %s",
                                entity_name,
                                pw_meta.remarks,
                            )
                            # Preserve initial metrics and diagnostics
                            if not pw_meta.response_time_ms and metadata.response_time_ms:
                                pw_meta.response_time_ms = metadata.response_time_ms
                            if not pw_meta.http_status and metadata.http_status:
                                pw_meta.http_status = metadata.http_status

                            if metadata.remarks and "SECTION_NOT_FOUND" in metadata.remarks:
                                if hasattr(metadata, "raw_metadata") and isinstance(metadata.raw_metadata, dict):
                                    metadata.raw_metadata["playwright_fallback_remarks"] = pw_meta.remarks
                            else:
                                metadata = pw_meta
                                raw_bytes = pw_bytes
                    except Exception as pw_err:
                        self.logger.warning("Playwright fallback execution encountered error: %s", pw_err)

                err_msg = metadata.remarks or f"Scraper metadata validation failed for '{entity_name}'"
                self.logger.warning(
                    "SCRAPING VALIDATION FAILED: Validation check returned False for %s scraper on %s.",
                    method_name,
                    entity_name,
                )
                final_method = _resolve_final_access_method(scraper, metadata, method_name)
                return SourceAccessResult(
                    metadata=metadata,
                    raw_content=raw_bytes,
                    access_method_used=final_method,
                    api_attempted=plan.should_attempt_api,
                    api_succeeded=False,
                    error_message=err_msg,
                )

            final_method = _resolve_final_access_method(scraper, metadata, method_name)
            self.logger.info(
                "SCRAPING SUCCESS: Acquired publication metadata via %s scraper for source '%s'.",
                final_method,
                source.source_name,
            )
            return SourceAccessResult(
                metadata=metadata,
                raw_content=raw_bytes,
                access_method_used=final_method,
                api_attempted=plan.should_attempt_api,
                api_succeeded=False,
                error_message=None,
            )
        except CANCELLATION_EXCEPTIONS:
            raise
        except AccessDeniedError as exc:
            err_msg = str(exc)
            if "SOURCE_UNAVAILABLE/ACCESS_DENIED" not in err_msg:
                err_msg = f"SOURCE_UNAVAILABLE/ACCESS_DENIED: {exc}"
            self._store_cache_failure(
                active_cache,
                scraper_key_str,
                target_endpoint,
                err_msg,
                http_status=403,
                origin_consumer_id=consumer_id,
            )
            self.logger.warning(
                "ACCESS DENIED (403): Access forbidden for source '%s' (%s). No bypass attempted: %s",
                source.source_name,
                target_endpoint,
                err_msg,
            )
            meta = PublicationMetadata(
                source_name=source.source_name,
                http_status=403,
                remarks=err_msg,
            )
            return SourceAccessResult(
                metadata=meta,
                raw_content=None,
                access_method_used=method_name,
                api_attempted=plan.should_attempt_api,
                api_succeeded=False,
                error_message=err_msg,
            )
        except Exception as exc:
            self._store_cache_failure(
                active_cache,
                scraper_key_str,
                target_endpoint,
                str(exc),
                origin_consumer_id=consumer_id,
            )
            err_msg = str(exc)
            self.logger.error(
                "SCRAPING FAILURE: Scraper failed for source '%s' (%s): %s",
                source.source_name,
                target_endpoint,
                err_msg,
            )
            meta = PublicationMetadata(
                source_name=source.source_name,
                remarks=err_msg,
            )
            return SourceAccessResult(
                metadata=meta,
                raw_content=None,
                access_method_used=method_name,
                api_attempted=plan.should_attempt_api,
                api_succeeded=False,
                error_message=err_msg,
            )


# Module-level instance and convenience helper
_default_access_manager = SourceAccessManager()


def access_source(source: Source, fallback_on_api_error: bool = True) -> SourceAccessResult:
    """Convenience function to access a source via the default access manager."""
    return _default_access_manager.access_source(source, fallback_on_api_error=fallback_on_api_error)


__all__ = [
    "AcquisitionPlan",
    "SourceAccessManager",
    "SourceAccessResult",
    "access_source",
    "resolve_acquisition_endpoint",
    "resolve_acquisition_plan",
]
