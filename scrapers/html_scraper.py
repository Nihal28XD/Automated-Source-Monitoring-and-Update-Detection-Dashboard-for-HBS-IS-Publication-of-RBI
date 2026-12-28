"""HTML source scraper implementation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from bs4 import BeautifulSoup
from requests.models import Response

from database.models import Source
from services.metadata_service import MetadataProcessingError, MetadataService
from utils.exceptions import ScraperError

from .base_scraper import BaseScraper, PublicationMetadata
from .discovery import (
    PublicationFamilyMatcher,
    filter_and_validate_candidates,
    is_latest_target,
    rank_and_select_latest_candidate,
)
from .html_strategies import (
    BaseHTMLExtractionStrategy,
    get_html_extraction_strategy,
    is_javascript_shell,
)



@dataclass
class HTMLScraperSelectors:
    """CSS selector configuration for HTML metadata extraction."""

    publication_title: str
    publication_url: Optional[str] = None
    publication_year: Optional[str] = None
    publication_date: Optional[str] = None
    title_attribute: Optional[str] = None
    url_attribute: str = "href"
    date_attribute: Optional[str] = None


class HTMLScraper(BaseScraper):
    """Generic HTML scraper with source-specific extraction strategy support."""

    def __init__(
        self,
        source: Source,
        selectors: Optional[HTMLScraperSelectors] = None,
        metadata_service: Optional[MetadataService] = None,
        strategy: Optional[BaseHTMLExtractionStrategy] = None,
        **kwargs: object,
    ) -> None:
        self.allow_browser = kwargs.pop("allow_browser", True)
        self.allow_discovery_adapter = kwargs.pop("allow_discovery_adapter", True)
        super().__init__(source, **kwargs)
        self.selectors = selectors or HTMLScraperSelectors(publication_title="title, h1, .title, a")
        self._metadata_service = metadata_service or MetadataService()
        self.strategy = strategy or get_html_extraction_strategy(source)
        self._response: Optional[Response] = None
        self._downloaded_content: Optional[bytes] = None
        self.logger.debug(
            "Configured HTML scraper strategy %s for source %s (target_url: %s)",
            self.strategy.__class__.__name__,
            self.source.source_name,
            self.target_url,
        )

    def get_downloaded_content(self) -> Optional[bytes]:
        """Return the binary content of the downloaded publication document, if any."""
        return self._downloaded_content

    def fetch(self) -> bytes:
        """Download HTML content from the resolved target URL."""
        if getattr(self, "landing_content", None) is not None:
            self.logger.debug("Reusing cached landing page content for %s", self.target_url)
            return self.landing_content

        target_url = getattr(self, "target_url", None) or self.strategy.build_target_url(self.source)
        pref_lang = getattr(self.hbs_table, "preferred_language", None) or getattr(self.source, "preferred_language", None) or "English"
        lang_handling = getattr(self.hbs_table, "language_handling", None) or getattr(self.source, "language_handling", None) or "AUTO"

        if (lang_handling and lang_handling.upper() == "AUTO") or pref_lang:
            from scrapers.language_resolver import get_language_resolver
            resolver = get_language_resolver()
            lang_res = resolver.resolve_to_english(
                url=target_url,
                http_client=self.http_client,
                preferred_language=pref_lang,
                language_handling=lang_handling,
                source=self.source,
                table=self.hbs_table,
            )
            if lang_res.status == "ACCESS_RESTRICTED":
                from utils.exceptions import AccessDeniedError
                err_msg = lang_res.error_message or f"SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden) for {target_url}"
                self.logger.warning(err_msg)
                raise AccessDeniedError(err_msg, url=target_url, response=lang_res.response, status_code=403)
            if lang_res.status == "LANGUAGE_SWITCH_FAILED":
                err_msg = lang_res.error_message or f"LANGUAGE_SWITCH_FAILED: English language switch failed for '{self.source.source_name}'."
                self.logger.warning(err_msg)
                raise ScraperError(err_msg)
            if lang_res.content:
                if lang_res.response:
                    self._response = lang_res.response
                return lang_res.content

        try:
            response = self.safe_request(target_url)
            self._response = response
            self.logger.debug(
                "Fetched HTML content from %s with status %s",
                self._response.url,
                response.status_code,
            )
            return response.content
        except ScraperError as exc:
            self.logger.error(
                "HTML fetch failed for source %s (%s): %s",
                self.source.source_name,
                target_url,
                exc,
            )
            raise

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract publication metadata from HTML content using strategy candidate discovery, relevance validation, and ranking."""
        metadata = PublicationMetadata(source_name=self.source.source_name)

        if self._response is not None:
            metadata.http_status = getattr(self._response, "status_code", None)
            headers = getattr(self._response, "headers", {}) or {}
            metadata.etag = headers.get("ETag") if hasattr(headers, "get") else None
            metadata.last_modified = headers.get("Last-Modified") if hasattr(headers, "get") else None
            elapsed_obj = getattr(self._response, "elapsed", None)
            if elapsed_obj is not None and hasattr(elapsed_obj, "total_seconds"):
                try:
                    metadata.response_time_ms = int(elapsed_obj.total_seconds() * 1000)
                except Exception:
                    pass
            metadata.publication_url = getattr(self._response, "url", None)

        if self._response is not None and getattr(self._response, "status_code", None) == 304:
            prev = getattr(self, "previous_metadata", None)
            if prev:
                metadata.publication_title = prev.publication_title
                metadata.publication_period = prev.publication_period
                metadata.publication_year = prev.publication_year
                metadata.reporting_year = prev.reporting_year
                metadata.publication_date = prev.publication_date
                metadata.version = prev.version
                metadata.edition = prev.edition
                metadata.volume = prev.volume
                metadata.file_name = prev.file_name
                metadata.content_type = prev.content_type
                metadata.file_size = prev.file_size
                metadata.file_hash = prev.file_hash
                metadata.candidate_display_text = prev.candidate_display_text
                metadata.candidate_href = prev.candidate_href
                metadata.resolved_url = prev.resolved_url
                metadata.parent_section = prev.parent_section
                metadata.source_page_url = prev.source_page_url
                metadata.anchor_attributes = prev.anchor_attributes
                metadata.resource_id = prev.resource_id
                metadata.discovery_method = prev.discovery_method
                metadata.candidates_found = prev.candidates_found
                metadata.accepted_candidates = prev.accepted_candidates
                metadata.rejected_candidates = prev.rejected_candidates
                metadata.etag = self._response.headers.get("ETag") or prev.etag
                metadata.last_modified = self._response.headers.get("Last-Modified") or prev.last_modified
            metadata.remarks = "HTTP 304 Not Modified: Document unchanged."
            return metadata

        # Enforce error precedence: HTTP 401/403/404/5xx must never be overwritten by SECTION_NOT_FOUND
        if metadata.http_status is not None and metadata.http_status >= 400:
            if metadata.http_status in (401, 403):
                metadata.status = "ACCESS_RESTRICTED"
                metadata.remarks = f"ACCESS_RESTRICTED: Source returned HTTP {metadata.http_status}."
            else:
                metadata.status = "SOURCE_UNAVAILABLE"
                metadata.remarks = f"SOURCE_UNAVAILABLE: Source returned HTTP {metadata.http_status}."
            metadata.publication_title = None
            metadata.file_hash = None
            return metadata

        try:
            soup = BeautifulSoup(raw_content, "html.parser")
            raw_url = metadata.publication_url
            if not isinstance(raw_url, str) or not raw_url.strip():
                raw_url = getattr(self, "target_url", None) or self.source.source_url
            target_url = str(raw_url or "")

            tbl_name = getattr(self.hbs_table, "table_name", None) if getattr(self, "hbs_table", None) else None
            pub_name = getattr(self.hbs_table, "publication_name", None) if getattr(self, "hbs_table", None) else self.source.publication_name
            pub_target = getattr(self.hbs_table, "publication_target", None) if getattr(self, "hbs_table", None) else None
            pub_section = getattr(self.hbs_table, "publication_section", None) if getattr(self, "hbs_table", None) else None
            pub_variant = getattr(self.hbs_table, "publication_variant", None) if getattr(self, "hbs_table", None) else None
            pub_keywords = getattr(self.hbs_table, "publication_keywords", None) if getattr(self, "hbs_table", None) else None
            pub_exclude_keywords = getattr(self.hbs_table, "publication_exclude_keywords", None) if getattr(self, "hbs_table", None) else None
            org_name = getattr(self.source, "organization", None)

            metadata.publication_target = pub_target
            metadata.publication_section = pub_section
            metadata.publication_variant = pub_variant
            metadata.required_variant = pub_variant

            # Direct document endpoint check: if target URL is a direct document (e.g. .pdf, .xlsx), do not require section
            url_clean = (target_url or "").lower().split("?")[0]
            is_direct_doc = any(url_clean.endswith(ext) for ext in (".pdf", ".xlsx", ".xls", ".csv", ".zip"))

            # Check if received an unrendered JavaScript shell (SPA)
            is_dynamic_shell = getattr(self.strategy, "is_dynamic_shell", False) or is_javascript_shell(soup)

            candidates = self.strategy.extract_candidates(soup, target_url, publication_section=pub_section if not is_direct_doc else None)
            section_found = getattr(self.strategy, "last_section_found", None)
            metadata.section_found = section_found
            # Check if source or endpoint is supported by a discovery adapter (e.g. MOSPI REST APIs)
            if self.allow_discovery_adapter:
                from scrapers.adapters import get_discovery_adapter
                adapter = get_discovery_adapter(self.source, self.hbs_table, target_url=target_url, http_client=self.http_client)
                if adapter and (is_dynamic_shell or not candidates):
                    discovery_res = adapter.discover()
                    metadata.diagnostics = discovery_res.diagnostics.to_dict()
                    metadata.requests_attempted = discovery_res.diagnostics.requests_attempted
                    metadata.pages_examined = discovery_res.diagnostics.pages_examined
                    metadata.candidates_found = discovery_res.diagnostics.candidates_found
                    metadata.selected_candidate = discovery_res.selected_candidate
                    metadata.resolved_document_url = discovery_res.document_url
                    metadata.failure_reason = discovery_res.diagnostics.failure_reason

                    if discovery_res.success and discovery_res.selected_candidate:
                        selected = discovery_res.selected_candidate
                        metadata.selected_variant = selected.get("selected_variant") or pub_variant
                        metadata.publication_title = selected["title"]
                        metadata.candidate_display_text = selected.get("candidate_display_text") or selected["title"]
                        metadata.resolved_url = selected.get("document_url") or selected["url"]
                        metadata.document_url = selected.get("document_url") or selected["url"]
                        metadata.publication_url = selected.get("document_url") or selected["url"]
                        metadata.parent_section = selected.get("section") or pub_section
                        metadata.section_found = True
                        metadata.source_page_url = target_url
                        metadata.discovery_method = selected.get("discovery_method") or "DISCOVERY_ADAPTER"
                        metadata.publication_period = selected.get("period")
                        metadata.publication_date = selected.get("date")
                        metadata.publication_year = selected.get("end_year") or selected.get("year")
                        metadata.reporting_year = metadata.publication_year
                        metadata.accepted_candidates = discovery_res.candidates
                        metadata.status = "SUCCESS"
                        metadata.remarks = discovery_res.remarks

                        # Use adapter-acquired bytes directly when available (e.g. dynamic dashboard Excel exports)
                        if getattr(discovery_res, "raw_content", None):
                            raw_bytes = discovery_res.raw_content
                            self._downloaded_content = raw_bytes
                            metadata.http_status = 200
                            metadata.file_hash = selected.get("file_hash") or self.calculate_hash(raw_bytes)
                            metadata.file_size = len(raw_bytes)
                            metadata.file_name = selected.get("file_name") or metadata.file_name
                            metadata.artifact_type = selected.get("artifact_type") or metadata.artifact_type
                            metadata.content_type = selected.get("content_type") or metadata.content_type
                            metadata.raw_metadata = {
                                "content_hash": selected.get("content_hash"),
                                "effective_filters": selected.get("effective_filters"),
                                "record_count": selected.get("record_count"),
                                "unique_states_count": selected.get("unique_states_count"),
                            }
                            return metadata

                        # Follow selected document URL to download bytes and compute hash
                        selected_doc_url = selected.get("document_url") or selected.get("url")
                        if selected_doc_url:
                            try:
                                self.logger.info("Following discovery adapter document URL: %s", selected_doc_url)
                                req_headers = {}
                                prev_meta = getattr(self, "previous_metadata", None)
                                if prev_meta and prev_meta.document_url == selected_doc_url:
                                    if prev_meta.etag:
                                        req_headers["If-None-Match"] = prev_meta.etag
                                    if prev_meta.last_modified:
                                        req_headers["If-Modified-Since"] = prev_meta.last_modified
                                doc_resp = self.safe_request(selected_doc_url, headers=req_headers if req_headers else None)
                                if doc_resp:
                                    if doc_resp.status_code == 304:
                                        metadata.http_status = 304
                                        metadata.file_hash = prev_meta.file_hash if prev_meta else None
                                        metadata.etag = prev_meta.etag if prev_meta else None
                                        metadata.last_modified = prev_meta.last_modified if prev_meta else None
                                        metadata.remarks = "HTTP 304 Not Modified: Document unchanged."
                                    elif doc_resp.content:
                                        self._downloaded_content = doc_resp.content
                                        metadata.http_status = doc_resp.status_code
                                        metadata.file_hash = self.calculate_hash(doc_resp.content)
                                        metadata.file_size = len(doc_resp.content)
                                        metadata.content_type = doc_resp.headers.get("Content-Type", "")
                                        content_disp = doc_resp.headers.get("Content-Disposition", "")
                                        metadata.file_name = self._metadata_service.extract_filename(
                                            doc_resp.url, content_disposition=content_disp
                                        )
                                        metadata.etag = doc_resp.headers.get("ETag") or metadata.etag
                                        metadata.last_modified = doc_resp.headers.get("Last-Modified") or metadata.last_modified
                            except Exception as doc_err:
                                self.logger.warning("Could not download discovered document %s: %s", selected_doc_url, doc_err)
                                metadata.file_hash = None
                                metadata.remarks = f"Document download failed for {selected_doc_url}: {doc_err}"
                        return metadata
                    elif discovery_res.status in (
                        "SSL_CERTIFICATE_FAILURE",
                        "ACCESS_RESTRICTED",
                        "SOURCE_UNAVAILABLE",
                        "EXPORT_CONTROL_NOT_READY",
                        "INVALID_ARTIFACT",
                        "DYNAMIC_PAGE_UNRESOLVED",
                        "BROWSER_REQUIRED",
                    ):
                        metadata.remarks = discovery_res.remarks
                        metadata.status = discovery_res.status
                        metadata.failure_reason = discovery_res.diagnostics.failure_reason
                        metadata.publication_title = None
                        metadata.file_hash = None
                        return metadata
                    elif discovery_res.status == "SECTION_NOT_FOUND":
                        metadata.remarks = discovery_res.remarks
                        metadata.status = "SECTION_NOT_FOUND"
                        metadata.failure_reason = discovery_res.diagnostics.failure_reason
                        metadata.publication_title = None
                        metadata.file_hash = None
                        return metadata
                    elif discovery_res.status in ("TARGET_NOT_FOUND", "EMPTY_RESULTS"):
                        metadata.remarks = discovery_res.remarks
                        metadata.status = discovery_res.status
                        metadata.failure_reason = discovery_res.diagnostics.failure_reason
                        metadata.publication_title = None
                        metadata.file_hash = None
                        return metadata

            if is_dynamic_shell and not candidates:
                metadata.remarks = (
                    "DYNAMIC_PAGE_UNRESOLVED: Monitored page is a client-side JavaScript application shell "
                    "without server-rendered publication data."
                )
                metadata.status = "DYNAMIC_PAGE_UNRESOLVED"
                metadata.section_found = None
                metadata.publication_title = None
                metadata.file_hash = None
                metadata.accepted_candidates = []
                metadata.rejected_candidates = []
                self.logger.warning(
                    "Table %s: Received client-side JavaScript shell at %s (DYNAMIC_PAGE_UNRESOLVED)",
                    getattr(self.hbs_table, "table_number", "N/A"),
                    target_url,
                )
                return metadata

            # Check if publication_section was configured but not found on page
            if not is_direct_doc and pub_section and section_found is False:
                metadata.remarks = f"SECTION_NOT_FOUND: Configured publication section '{pub_section}' was not found on the page."
                metadata.status = "SECTION_NOT_FOUND"
                metadata.publication_title = None
                metadata.file_hash = None
                metadata.accepted_candidates = []
                metadata.rejected_candidates = []
                self.logger.warning(
                    "Table %s: Configured publication section '%s' was not found on endpoint %s (SECTION_NOT_FOUND)",
                    getattr(self.hbs_table, "table_number", "N/A"),
                    pub_section,
                    target_url,
                )
                return metadata


            # Guard against unconfigured tables establishing misleading baselines from random page content
            if not pub_target and not pub_section and not pub_keywords and not tbl_name and not pub_name and getattr(self, "hbs_table", None) is not None:
                metadata.remarks = "PUBLICATION_TARGET_NOT_CONFIGURED: Neither publication_target nor publication_section is configured for this table."
                metadata.publication_title = None
                metadata.file_hash = None
                metadata.accepted_candidates = []
                metadata.rejected_candidates = []
                self.logger.warning(
                    "Table %s: Neither publication_target nor publication_section is configured (PUBLICATION_TARGET_NOT_CONFIGURED)",
                    getattr(self.hbs_table, "table_number", "N/A"),
                )
                return metadata

            # Parse dates on candidate objects
            for c in candidates:
                if c.get("date_str") and not c.get("date"):
                    c["date"] = self._parse_date(c["date_str"])

            # Validate and filter candidate relevance using configuration-driven target rules
            accepted_candidates, rejected_candidates = filter_and_validate_candidates(
                candidates,
                table_name=tbl_name,
                publication_name=pub_name,
                publication_target=pub_target,
                publication_section=pub_section,
                publication_keywords=pub_keywords,
                publication_exclude_keywords=pub_exclude_keywords,
                organization=org_name,
                endpoint_url=target_url,
                source_url=self.source.source_url,
            )

            metadata.accepted_candidates = accepted_candidates
            metadata.rejected_candidates = rejected_candidates

            self.logger.info(
                "Publication candidate evaluation for source '%s' (Target: %r, Section: %r, Variant: %r): %d discovered, %d accepted, %d rejected",
                self.source.source_name,
                pub_target,
                pub_section,
                pub_variant,
                len(candidates),
                len(accepted_candidates),
                len(rejected_candidates),
            )

            if accepted_candidates:
                selected = rank_and_select_latest_candidate(
                    accepted_candidates,
                    table_name=tbl_name,
                    publication_name=pub_name,
                    publication_target=pub_target,
                    publication_section=pub_section,
                    publication_variant=pub_variant,
                    publication_keywords=pub_keywords,
                    publication_exclude_keywords=pub_exclude_keywords,
                    organization=org_name,
                    endpoint_url=target_url,
                    source_url=self.source.source_url,
                )

                if selected:
                    metadata.selected_variant = selected.get("selected_variant") or pub_variant
                    metadata.publication_title = selected["title"]
                    metadata.candidate_display_text = selected.get("candidate_display_text") or selected.get("display_text") or selected["title"]
                    metadata.candidate_href = selected.get("candidate_href") or selected.get("exact_href") or selected.get("raw_href")
                    metadata.resolved_url = selected.get("resolved_url") or selected.get("resolved_absolute_url") or selected["url"]
                    metadata.parent_section = selected.get("parent_section") or selected.get("section")
                    metadata.source_page_url = selected.get("source_page_url") or target_url
                    metadata.anchor_attributes = selected.get("anchor_attributes")
                    metadata.discovery_method = selected.get("discovery_method") or "HTML_SECTION_LINK"
                    metadata.publication_period = selected.get("period")
                    metadata.publication_url = selected["url"]
                    metadata.document_url = selected.get("document_url") or selected.get("resolved_url") or selected["url"]
                    metadata.publication_date = selected.get("date") or (self._parse_date(selected["date_str"]) if selected.get("date_str") else None)
                    metadata.publication_year = selected.get("end_year") or selected.get("year") or self._metadata_service.extract_year(
                        publication_title=selected["title"],
                        publication_date=metadata.publication_date,
                        filename=selected["url"],
                    )
                    metadata.reporting_year = metadata.publication_year
                    metadata.version = selected.get("version")
                    metadata.edition = selected.get("edition")
                    metadata.volume = selected.get("volume")
                    metadata.file_name = self._metadata_service.extract_filename(selected["url"])

                    # Follow selected publication/document URL and download actual publication bytes
                    selected_url = selected.get("resolved_url") or selected.get("url", "")
                    if selected_url and selected_url != target_url:
                        try:
                            self.logger.info("Following selected publication URL: %s", selected_url)
                            # Prepare conditional HTTP headers if previous metadata is available
                            req_headers = {}
                            prev_meta = getattr(self, "previous_metadata", None)
                            if prev_meta and prev_meta.document_url == selected_url:
                                if prev_meta.etag:
                                    req_headers["If-None-Match"] = prev_meta.etag
                                if prev_meta.last_modified:
                                    req_headers["If-Modified-Since"] = prev_meta.last_modified

                            doc_resp = self.safe_request(selected_url, headers=req_headers if req_headers else None)
                            if doc_resp:
                                if doc_resp.status_code == 304:
                                    self.logger.info("Conditional HTTP 304 Not Modified received for %s", selected_url)
                                    metadata.http_status = 304
                                    metadata.file_hash = prev_meta.file_hash if prev_meta else None
                                    metadata.document_url = selected_url
                                    metadata.publication_url = selected_url
                                    metadata.etag = prev_meta.etag if prev_meta else None
                                    metadata.last_modified = prev_meta.last_modified if prev_meta else None
                                    metadata.remarks = "HTTP 304 Not Modified: Document unchanged."
                                elif doc_resp.content:
                                    content_type = doc_resp.headers.get("Content-Type", "").lower()
                                    content_disp = doc_resp.headers.get("Content-Disposition", "")
                                    metadata.content_disposition = content_disp
                                    metadata.file_name = self._metadata_service.extract_filename(
                                        doc_resp.url, content_disposition=content_disp
                                    )
                                    is_doc_binary = (
                                        any(selected_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"])
                                        or any(doc_resp.url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"])
                                        or "application/" in content_type
                                        or "octet-stream" in content_type
                                        or doc_resp.content.startswith(b"%PDF-")
                                        or doc_resp.content.startswith(b"PK\x03\x04")
                                    )

                                    if not is_doc_binary and ("text/html" in content_type or doc_resp.content.lstrip().startswith(b"<!DOCTYPE") or doc_resp.content.lstrip().startswith(b"<html")):
                                        # Intermediate detail HTML: search for direct download link
                                        sub_soup = BeautifulSoup(doc_resp.content, "html.parser")
                                        doc_links = []
                                        from urllib.parse import urljoin
                                        for sub_a in sub_soup.find_all("a", href=True):
                                            sub_href = sub_a["href"].strip()
                                            if not sub_href or sub_href.startswith("javascript") or sub_href.startswith("#") or sub_href.startswith("mailto:"):
                                                continue
                                            sub_full = urljoin(doc_resp.url, sub_href)
                                            if any(sub_full.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"]) or "download" in sub_full.lower() or "rbidocs" in sub_full.lower():
                                                doc_links.append(sub_full)

                                        if doc_links:
                                            try:
                                                final_resp = self.safe_request(doc_links[0])
                                                if final_resp and final_resp.content:
                                                    from services.source_destination_service import sniff_artifact_format
                                                    _f_fmt, _f_ct = sniff_artifact_format(
                                                        final_resp.content,
                                                        mime_type=final_resp.headers.get("Content-Type", ""),
                                                        filename=final_resp.url,
                                                    )
                                                    self._downloaded_content = final_resp.content
                                                    metadata.file_hash = self.calculate_hash(final_resp.content)
                                                    metadata.document_url = final_resp.url
                                                    metadata.publication_url = final_resp.url
                                                    metadata.content_type = _f_ct or final_resp.headers.get("Content-Type", "application/pdf")
                                                    if _f_fmt not in ("UNKNOWN", "EMPTY"):
                                                        metadata.artifact_type = _f_fmt
                                                    metadata.file_size = len(final_resp.content)
                                                    metadata.http_status = final_resp.status_code
                                                    metadata.etag = final_resp.headers.get("ETag") or metadata.etag
                                                    metadata.last_modified = final_resp.headers.get("Last-Modified") or metadata.last_modified
                                                    sub_disp = final_resp.headers.get("Content-Disposition", "")
                                                    metadata.file_name = self._metadata_service.extract_filename(
                                                        final_resp.url, content_disposition=sub_disp
                                                    )
                                            except Exception as sub_err:
                                                self.logger.debug("Failed fetching subpage document %s: %s", doc_links[0], sub_err)
                                                self._downloaded_content = doc_resp.content
                                                metadata.file_hash = self.calculate_hash(doc_resp.content)
                                                metadata.document_url = doc_resp.url
                                                metadata.publication_url = doc_resp.url
                                                metadata.content_type = content_type or "text/html"
                                                metadata.file_size = len(doc_resp.content)
                                                metadata.http_status = doc_resp.status_code
                                        else:
                                            # Check if intermediate page is an interactive dashboard
                                            dash_params = getattr(self.hbs_table, "get_dashboard_parameters", lambda: {})() if getattr(self, "hbs_table", None) else {}
                                            dash_res = None
                                            try:
                                                from scrapers.dashboard_scraper import DashboardScraper
                                                d_scraper = DashboardScraper(
                                                    self.source,
                                                    target_url=doc_resp.url,
                                                    hbs_table=self.hbs_table,
                                                    dashboard_parameters=dash_params,
                                                    timeout_seconds=self.timeout_seconds,
                                                )
                                                d_content, d_meta = d_scraper.acquire_via_browser() if not d_scraper.try_reproduce_discovered_request() else d_scraper.try_reproduce_discovered_request()
                                                if d_meta and d_meta.file_hash:
                                                    dash_res = (d_content, d_meta)
                                            except Exception as d_exc:
                                                self.logger.debug("Intermediate dashboard check failed: %s", d_exc)

                                            if dash_res is not None:
                                                d_content, d_meta = dash_res
                                                self._downloaded_content = d_content
                                                metadata.file_hash = d_meta.file_hash
                                                metadata.document_url = d_meta.document_url or doc_resp.url
                                                metadata.publication_url = d_meta.document_url or doc_resp.url
                                                metadata.content_type = d_meta.content_type or "text/csv"
                                                metadata.file_size = d_meta.file_size
                                                metadata.file_name = d_meta.file_name or metadata.file_name
                                                metadata.http_status = d_meta.http_status or 200
                                                metadata.acquisition_mode = d_meta.acquisition_mode
                                                metadata.dashboard_detected = d_meta.dashboard_detected
                                                metadata.download_control_found = d_meta.download_control_found
                                                metadata.download_method = d_meta.download_method
                                                metadata.artifact_type = d_meta.artifact_type
                                                metadata.dashboard_parameters = d_meta.dashboard_parameters
                                                metadata.effective_dashboard_state = d_meta.effective_dashboard_state
                                                metadata.discovered_request_reproducible = d_meta.discovered_request_reproducible
                                            else:
                                                self._downloaded_content = doc_resp.content
                                                metadata.file_hash = self.calculate_hash(doc_resp.content)
                                                metadata.document_url = doc_resp.url
                                                metadata.publication_url = doc_resp.url
                                                metadata.content_type = content_type or "text/html"
                                                metadata.file_size = len(doc_resp.content)
                                                metadata.http_status = doc_resp.status_code
                                    else:
                                        # Raw document bytes acquired — infer actual MIME/format from bytes first
                                        from services.source_destination_service import sniff_artifact_format
                                        _r_fmt, _r_ct = sniff_artifact_format(
                                            doc_resp.content,
                                            mime_type=content_type,
                                            filename=metadata.file_name or doc_resp.url,
                                        )
                                        self._downloaded_content = doc_resp.content
                                        metadata.file_hash = self.calculate_hash(doc_resp.content)
                                        metadata.document_url = doc_resp.url
                                        metadata.publication_url = doc_resp.url
                                        metadata.content_type = _r_ct or content_type or "application/octet-stream"
                                        if _r_fmt not in ("UNKNOWN", "EMPTY"):
                                            metadata.artifact_type = _r_fmt
                                        metadata.file_size = len(doc_resp.content)
                                        metadata.http_status = doc_resp.status_code
                                        metadata.etag = doc_resp.headers.get("ETag") or metadata.etag
                                        metadata.last_modified = doc_resp.headers.get("Last-Modified") or metadata.last_modified

                            # Inspect acquired PDF/Excel document internal title, opening content, and edition
                            if self._downloaded_content and metadata.file_hash:
                                from services.artifact_validation_service import ArtifactValidationService
                                art_kind = None
                                if self._downloaded_content.startswith(b"%PDF-") or "pdf" in (metadata.content_type or "").lower() or (metadata.document_url or "").lower().endswith(".pdf"):
                                    art_kind = "PDF"
                                elif self._downloaded_content.startswith(b"PK\x03\x04") or any((metadata.document_url or "").lower().endswith(ext) for ext in (".xlsx", ".xls")):
                                    art_kind = "XLSX"
                                if art_kind:
                                    metadata.artifact_type = metadata.artifact_type or art_kind
                                    doc_info = ArtifactValidationService.inspect_document_title_and_edition(
                                        self._downloaded_content,
                                        art_kind,
                                        expected_title=pub_target or pub_name or tbl_name,
                                    )
                                    if not doc_info["is_valid_content"]:
                                        self.logger.warning(
                                            "Acquired document %s rejected after content inspection: %s",
                                            metadata.document_url,
                                            doc_info["reason"],
                                        )
                                        rejected_candidates.append({
                                            "title": selected.get("title"),
                                            "url": metadata.document_url,
                                            "decision": "REJECTED",
                                            "reason": doc_info["reason"],
                                        })
                                        metadata.rejected_candidates = rejected_candidates
                                        metadata.file_hash = None
                                        metadata.publication_title = None
                                        metadata.status = "INVALID_ARTIFACT"
                                        metadata.remarks = f"INVALID_ARTIFACT: {doc_info['reason']}"
                                        return metadata
                                    if doc_info.get("detected_period") and not metadata.publication_period:
                                        metadata.publication_period = doc_info["detected_period"]
                                    if doc_info.get("detected_year") and (
                                        not metadata.publication_year
                                        or (not selected.get("end_year") and not selected.get("year"))
                                    ):
                                        metadata.publication_year = doc_info["detected_year"]
                                        metadata.reporting_year = doc_info["detected_year"]
                        except Exception as doc_exc:
                            self.logger.error("Could not follow publication URL %s: %s", selected_url, doc_exc)
                            metadata.file_hash = None
                            metadata.remarks = f"Document download failed for {selected_url}: {doc_exc}"
                    elif raw_content and not metadata.file_hash:
                        metadata.file_hash = self.calculate_hash(raw_content)
                        metadata.document_url = target_url
                        metadata.content_type = "text/html"
                        metadata.file_size = len(raw_content)

                    metadata.diagnostics = {
                        **(metadata.diagnostics or {}),
                        "selected_document_title": metadata.publication_title,
                        "detected_edition": metadata.publication_period or metadata.publication_year,
                        "candidate_relevance_score": selected.get("confidence_score"),
                        "selection_reason": selected.get("match_reason") or "Highest-ranked valid main publication edition",
                        "rejected_alternatives": [
                            {"title": r.get("title"), "url": r.get("url"), "reason": r.get("reason") or r.get("rejection_reason")}
                            for r in (rejected_candidates or [])[:15]
                        ],
                        "acquired_file_type": metadata.artifact_type or metadata.content_type,
                    }

                    self.logger.info(
                        "Selected publication: '%s' (Period: %s, Date: %s) | URL: %s | Doc: %s | SHA-256: %s",
                        metadata.publication_title,
                        metadata.publication_period,
                        metadata.publication_date,
                        metadata.publication_url,
                        metadata.document_url,
                        metadata.file_hash,
                    )
                else:
                    self.logger.warning(
                        "No matching candidate selected for source %s (variant: %s)",
                        self.source.source_name,
                        pub_variant,
                    )
                    metadata.publication_title = None
                    metadata.file_hash = None
                    if pub_variant:
                        metadata.remarks = f"VARIANT_NOT_FOUND: Configured publication_variant '{pub_variant}' not found for latest edition."
                    elif is_latest_target(pub_target):
                        metadata.remarks = "AMBIGUOUS_LATEST_CANDIDATE: Multiple candidates exist and recency cannot be determined reliably."
                    else:
                        metadata.remarks = "No relevant publication candidate found."
            elif len(candidates) == 0:
                # Check for interactive dashboard or browser fallback
                dash_params = getattr(self.hbs_table, "get_dashboard_parameters", lambda: {})() if getattr(self, "hbs_table", None) else {}
                raw_lower = raw_content.lower() if raw_content else b""
                target_str = (getattr(self.hbs_table, "publication_target", None) or "").lower()
                section_str = (getattr(self.hbs_table, "publication_section", None) or "").lower()
                
                is_dashboard = bool(
                    dash_params
                    or any(k in target_str for k in ["dashboard", "upag", "interactive"])
                    or any(k in section_str for k in ["dashboard", "upag", "interactive"])
                    or any(ind in raw_lower for ind in [b"highcharts", b"plotly", b"apexcharts", b"echarts", b"dashboard", b"<select", b"export", b"download", b"role=\"button\""])
                )

                dash_result = None
                if is_dashboard:
                    try:
                        from scrapers.dashboard_scraper import DashboardScraper
                        dash_scraper = DashboardScraper(
                            self.source,
                            target_url=target_url,
                            hbs_table=self.hbs_table,
                            dashboard_parameters=dash_params,
                            timeout_seconds=self.timeout_seconds,
                            allow_browser=getattr(self, "allow_browser", True),
                        )
                        # Preferred order: Direct reproduction first -> browser automation
                        reproduced = dash_scraper.try_reproduce_discovered_request()
                        if reproduced:
                            dash_content, dash_meta = reproduced
                        elif getattr(self, "allow_browser", True):
                            dash_content, dash_meta = dash_scraper.acquire_via_browser()
                        else:
                            dash_content, dash_meta = None, None

                        if dash_meta and dash_meta.file_hash:
                            dash_result = (dash_content, dash_meta)
                    except Exception as dash_err:
                        self.logger.warning("Dashboard fallback acquisition failed for %s: %s", self.source.source_name, dash_err)

                if dash_result is not None:
                    dash_content, dash_meta = dash_result
                    metadata.file_hash = dash_meta.file_hash
                    metadata.publication_title = dash_meta.publication_title or getattr(self.hbs_table, "publication_name", None) or self.source.publication_name
                    metadata.document_url = dash_meta.document_url or target_url
                    metadata.publication_url = dash_meta.document_url or target_url
                    metadata.content_type = dash_meta.content_type or "text/csv"
                    metadata.file_size = dash_meta.file_size
                    metadata.file_name = dash_meta.file_name or metadata.file_name
                    metadata.http_status = dash_meta.http_status or 200
                    metadata.acquisition_mode = dash_meta.acquisition_mode
                    metadata.dashboard_detected = dash_meta.dashboard_detected
                    metadata.download_control_found = dash_meta.download_control_found
                    metadata.download_method = dash_meta.download_method
                    metadata.artifact_type = dash_meta.artifact_type
                    metadata.dashboard_parameters = dash_meta.dashboard_parameters
                    metadata.effective_dashboard_state = dash_meta.effective_dashboard_state
                    metadata.discovered_request_reproducible = dash_meta.discovered_request_reproducible
                    metadata.candidates_found = 1
                    metadata.remarks = dash_meta.remarks
                elif is_dashboard or "dashboard" in (target_url or "").lower():
                    # Strictly guard: do NOT hash landing page HTML when the source is a dashboard
                    metadata.publication_title = None
                    metadata.file_hash = None
                    metadata.document_url = None
                    metadata.remarks = "DOWNLOAD_CONTROL_NOT_FOUND: Interactive dashboard detected but download artifact could not be obtained."
                elif getattr(self, "hbs_table", None) is None or getattr(self.hbs_table, "publication_target", None) or getattr(self.hbs_table, "publication_section", None) or getattr(self.hbs_table, "table_name", None) or getattr(self.hbs_table, "publication_name", None):
                    # Verify static HTML page actually matches configured publication_target before hashing raw HTML
                    html_target_ok = True
                    if pub_target and not is_latest_target(pub_target):
                        page_title_txt = soup.title.get_text(" ", strip=True) if soup.title else ""
                        page_body_txt = soup.get_text(" ", strip=True)[:2000] if soup else ""
                        page_probe = f"{page_title_txt} {page_body_txt}".strip()
                        html_target_ok = bool(
                            page_probe
                            and PublicationFamilyMatcher.match_candidate(pub_target, page_probe, target_url).is_match
                        )
                    if not html_target_ok:
                        metadata.publication_title = None
                        metadata.file_hash = None
                        metadata.document_url = None
                        metadata.remarks = "No relevant publication candidate found."
                    else:
                        # Normal static single-page raw HTML document (legacy fallback)
                        metadata.publication_title = getattr(self.hbs_table, "publication_name", None) if getattr(self, "hbs_table", None) else self.source.publication_name
                        metadata.document_url = target_url
                        metadata.content_type = "text/html"
                        metadata.file_size = len(raw_content) if raw_content else 0
                        metadata.file_hash = self.calculate_hash(raw_content) if raw_content else None
                        metadata.publication_year = self._metadata_service.extract_year(
                            publication_title=metadata.publication_title,
                        )
                        metadata.reporting_year = metadata.publication_year
                else:
                    metadata.remarks = "PUBLICATION_TARGET_NOT_CONFIGURED: Neither publication_target nor publication_section is configured for this table."
                    metadata.publication_title = None
                    metadata.file_hash = None
            else:
                self.logger.warning(
                    "No relevant publication candidate found for source %s",
                    self.source.source_name,
                )
                metadata.publication_title = None
                metadata.file_hash = None
                metadata.remarks = "No relevant publication candidate found."

        except Exception as exc:
            self.logger.exception(
                "Failed to extract HTML metadata for source %s",
                self.source.source_name,
            )
            metadata.remarks = f"Extraction failed: {exc}"
            metadata.publication_title = None
            metadata.file_hash = None
        return metadata

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate extracted metadata for completeness and basic consistency."""
        if metadata.http_status == 304:
            return True
        if metadata.remarks and any(
            err in metadata.remarks
            for err in [
                "No distinct publication",
                "No relevant publication",
                "SECTION_NOT_FOUND",
                "PUBLICATION_TARGET_NOT_CONFIGURED",
                "DYNAMIC_PAGE_UNRESOLVED",
                "BROWSER_REQUIRED",
                "TARGET_NOT_FOUND",
                "EMPTY_RESULTS",
                "Extraction failed",
                "Document download failed",
            ]
        ):
            return False

        if not metadata.publication_title:
            return False

        if not metadata.publication_url:
            return False

        if not metadata.file_hash:
            return False

        return True

    def _parse_date(self, value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None

        try:
            return self._metadata_service.normalize_date(value)
        except MetadataProcessingError:
            self.logger.debug("Unable to parse publication date from %r", value)
            return None


__all__ = ["HTMLScraper", "HTMLScraperSelectors"]
