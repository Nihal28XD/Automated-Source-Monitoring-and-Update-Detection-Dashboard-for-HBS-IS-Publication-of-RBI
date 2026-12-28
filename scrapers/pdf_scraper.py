"""PDF source scraper implementation."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Dict, List, Optional
from requests.models import Response

import fitz  # PyMuPDF

from database.models import Source
from services.metadata_service import MetadataService
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.pdf_strategies import GenericPDFDiscoveryStrategy, WSSDiscoveryStrategy
from utils.exceptions import ScraperError


class PDFScraper(BaseScraper):
    """Scraper implementation for PDF document sources."""

    def __init__(
        self,
        source: Source,
        metadata_service: Optional[MetadataService] = None,
        **kwargs: object,
    ) -> None:
        super().__init__(source, **kwargs)
        self._metadata_service = metadata_service or MetadataService()
        self._response: Optional[Response] = None
        self._discovered_candidates: List[Dict[str, Any]] = []
        self._selected_candidate: Optional[Dict[str, Any]] = None
        self._adapter_diagnostics: Optional[Dict[str, Any]] = None

    def fetch(self) -> bytes:
        """Download raw PDF bytes from the source URL or discover direct PDF URL if landing page."""
        target_url = getattr(self, "target_url", None) or self.source.source_url
        try:
            landing = getattr(self, "landing_content", None)
            if landing is not None:
                landing_bytes = landing if isinstance(landing, bytes) else landing.encode("utf-8")
                if landing_bytes.startswith(b"%PDF-"):
                    return landing_bytes
                response_content = landing_bytes
                content_type = "text/html"
                is_html = True
            else:
                response = self.safe_request(target_url)
                self._response = response
                content_type = response.headers.get("Content-Type", "").lower()
                response_content = response.content
                is_html = (
                    "text/html" in content_type
                    or response_content.lstrip().startswith(b"<!DOCTYPE")
                    or response_content.lstrip().startswith(b"<html")
                    or not response_content.startswith(b"%PDF-")
                )

            if is_html:
                self.logger.info(
                    "Source URL '%s' returned HTML landing page (Content-Type: %s). Initiating PDF discovery workflow...",
                    target_url,
                    content_type,
                )
                pref_lang = getattr(self.hbs_table, "preferred_language", None) or getattr(self.source, "preferred_language", None) or "English"
                lang_handling = getattr(self.hbs_table, "language_handling", None) or getattr(self.source, "language_handling", None) or "AUTO"
                if landing is None and ((lang_handling and lang_handling.upper() == "AUTO") or pref_lang):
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
                    if lang_res.status == "LANGUAGE_SWITCH_FAILED":
                        err_msg = lang_res.error_message or f"LANGUAGE_SWITCH_FAILED: English language switch failed for '{self.source.source_name}'."
                        self.logger.warning(err_msg)
                        raise ScraperError(err_msg)
                    if lang_res.content:
                        response_content = lang_res.content
                        if lang_res.resolved_url:
                            target_url = lang_res.resolved_url

                from scrapers.adapters import get_discovery_adapter
                adapter = get_discovery_adapter(self.source, self.hbs_table, target_url=target_url, http_client=self.http_client)
                if adapter:
                    res = adapter.discover()
                    self._adapter_diagnostics = res.diagnostics.to_dict()
                    if res.success and res.selected_candidate and res.document_url:
                        pdf_resp = self.safe_request(res.document_url)
                        if pdf_resp and pdf_resp.content:
                            self._discovered_candidates = res.candidates
                            self._selected_candidate = res.selected_candidate
                            self._response = pdf_resp
                            return pdf_resp.content
                    elif res.status in ("BROWSER_REQUIRED", "DYNAMIC_PAGE_UNRESOLVED"):
                        raise ScraperError(res.remarks or f"{res.status}: Browser execution required for {target_url}")
                    elif res.status == "SECTION_NOT_FOUND":
                        raise ScraperError(res.remarks or f"SECTION_NOT_FOUND: Configured section not found on {target_url}")
                    elif res.status in ("TARGET_NOT_FOUND", "EMPTY_RESULTS"):
                        raise ScraperError(res.remarks or f"No matching publication candidate found on {target_url}")

                org_name = (getattr(self.source, "organization", "") or "").lower()
                pub_name = (getattr(self.hbs_table, "publication_name", "") or getattr(self.source, "publication_name", "") or "").lower()
                tbl_name = (getattr(self.hbs_table, "table_name", "") or "").lower()

                is_rbi_wss = (
                    ("reserve bank" in org_name or "rbi" in org_name)
                    and ("wss" in pub_name or "weekly statistical supplement" in pub_name or "wss" in tbl_name or "weekly statistical supplement" in tbl_name)
                )

                if is_rbi_wss:
                    discovery = WSSDiscoveryStrategy(self.source, self.hbs_table)
                else:
                    discovery = GenericPDFDiscoveryStrategy(self.source, self.hbs_table)

                candidates, pdf_bytes, pdf_response = discovery.discover_pdf_candidates(
                    target_url, response_content, self.safe_request
                )
                self._discovered_candidates = candidates
                if pdf_bytes and pdf_response:
                    self._response = pdf_response
                    self.logger.info(
                        "Successfully discovered and downloaded PDF from '%s' (%d bytes, status %d)",
                        pdf_response.url,
                        len(pdf_bytes),
                        pdf_response.status_code,
                    )
                    return pdf_bytes
                else:
                    self.logger.warning(
                        "PDF discovery workflow returned 0 valid PDF candidates for source %s",
                        self.source.source_name,
                    )

            return response.content
        except ScraperError:
            raise

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract metadata from raw PDF bytes."""
        metadata = PublicationMetadata(source_name=self.source.source_name)

        if getattr(self, "hbs_table", None):
            metadata.publication_target = getattr(self.hbs_table, "publication_target", None)
            metadata.publication_section = getattr(self.hbs_table, "publication_section", None)

        if self._discovered_candidates:
            metadata.candidates_found = len(self._discovered_candidates)
            metadata.accepted_candidates = self._discovered_candidates

        if self._response is not None:
            metadata.http_status = self._response.status_code
            metadata.etag = self._response.headers.get("ETag")
            metadata.last_modified = self._response.headers.get("Last-Modified")
            metadata.response_time_ms = int(
                self._response.elapsed.total_seconds() * 1000
            )
            metadata.publication_url = self._response.url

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
                metadata.document_url = prev.document_url
                metadata.etag = self._response.headers.get("ETag") or prev.etag
                metadata.last_modified = self._response.headers.get("Last-Modified") or prev.last_modified
            metadata.remarks = "HTTP 304 Not Modified: Document unchanged."
            return metadata

        content_type = ""
        if self._response is not None:
            content_type = self._response.headers.get("Content-Type", "").lower()

        # Check if content is valid PDF
        is_pdf = raw_content.startswith(b"%PDF-")
        if not is_pdf:
            err_msg = (
                f"Source URL '{metadata.publication_url or self.source.source_url}' returned HTML content "
                f"(Content-Type: {content_type or 'text/html'}). A direct PDF document URL must be discovered "
                f"rather than attempting PDF parsing."
            )
            self.logger.error(
                "PDFScraper error for source '%s': %s", self.source.source_name, err_msg
            )
            metadata.remarks = err_msg
            metadata.publication_title = None
            return metadata

        metadata.file_hash = self.calculate_hash(raw_content)
        metadata.document_url = metadata.publication_url or self.source.source_url
        metadata.content_type = "application/pdf"
        metadata.file_size = len(raw_content)
        metadata.file_name = self._metadata_service.extract_filename(
            metadata.publication_url or self.source.source_url
        )

        from scrapers.discovery import parse_period_and_years, parse_version_edition

        try:
            doc = fitz.open(stream=raw_content, filetype="pdf")
            pdf_info = self._metadata_service.parse_pdf_metadata(doc.metadata)
            doc.close()

            # Date extraction from filename or metadata
            date_match = re.search(r"(\d{2})(\d{2})(\d{4})", metadata.file_name or "")
            parsed_date = None
            if date_match:
                d_str = f"{date_match.group(1)}/{date_match.group(2)}/{date_match.group(3)}"
                try:
                    parsed_date = self._metadata_service.normalize_date(d_str)
                except Exception:
                    pass

            if not parsed_date and pdf_info.get("creation_date"):
                try:
                    c_date_str = pdf_info["creation_date"][:10]
                    parsed_date = datetime.strptime(c_date_str, "%Y-%m-%d")
                except Exception:
                    pass

            expected_pub_name = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name

            metadata.publication_date = parsed_date
            metadata.publication_year = (
                parsed_date.year
                if parsed_date
                else self._metadata_service.extract_year(
                    publication_title=expected_pub_name,
                    filename=metadata.file_name,
                )
            )
            metadata.reporting_year = metadata.publication_year

            if parsed_date:
                metadata.publication_title = (
                    f"{expected_pub_name} - {parsed_date.strftime('%B %d, %Y')}"
                )
            else:
                title = pdf_info.get("title") or expected_pub_name
                metadata.publication_title = self.normalize_text(title)

            p_str, sy, ey = parse_period_and_years(metadata.publication_title or "", metadata.file_name or "")
            metadata.publication_period = p_str
            metadata.version = parse_version_edition(metadata.publication_title or "", metadata.file_name or "")

            self.logger.info("PDF Metadata Extracted:")
            self.logger.info("  Title: %s", metadata.publication_title)
            self.logger.info("  Actual PDF URL: %s", metadata.publication_url)
            self.logger.info("  HTTP Status: %s", metadata.http_status)
            self.logger.info("  Downloaded PDF Size: %d bytes", len(raw_content))
            self.logger.info("  SHA-256 Hash: %s", metadata.file_hash)
            self.logger.info("  Publication Date: %s", metadata.publication_date)

        except Exception as exc:
            pymupdf_error = f"PyMuPDF failed to parse PDF from URL '{metadata.publication_url or self.source.source_url}': {exc}"
            self.logger.error(pymupdf_error)
            metadata.remarks = pymupdf_error
            metadata.publication_title = None

        if self._selected_candidate:
            metadata.publication_title = self._selected_candidate.get("title") or metadata.publication_title
            metadata.publication_period = self._selected_candidate.get("period") or metadata.publication_period
            metadata.publication_date = self._selected_candidate.get("date") or metadata.publication_date
            metadata.publication_year = self._selected_candidate.get("end_year") or self._selected_candidate.get("year") or metadata.publication_year
            metadata.reporting_year = metadata.publication_year
            metadata.selected_candidate = self._selected_candidate
            metadata.resolved_document_url = self._selected_candidate.get("document_url") or metadata.document_url
            metadata.discovery_method = self._selected_candidate.get("discovery_method") or "DISCOVERY_ADAPTER"

        if self._adapter_diagnostics:
            metadata.diagnostics = self._adapter_diagnostics
            metadata.requests_attempted = self._adapter_diagnostics.get("requests_attempted")
            metadata.pages_examined = self._adapter_diagnostics.get("pages_examined")
            metadata.candidates_found = self._adapter_diagnostics.get("candidates_found")
            metadata.failure_reason = self._adapter_diagnostics.get("failure_reason")

        return metadata

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate extracted PDF metadata."""
        if metadata.http_status == 304:
            return True
        if metadata.remarks and "HTML content" in metadata.remarks:
            return False
        is_valid = bool(metadata.publication_title and metadata.file_hash and not metadata.remarks)
        return is_valid


__all__ = ["PDFScraper"]
