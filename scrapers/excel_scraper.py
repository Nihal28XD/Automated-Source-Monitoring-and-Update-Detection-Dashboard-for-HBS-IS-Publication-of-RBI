"""Excel workbook source scraper implementation."""

from __future__ import annotations

from typing import Optional
from requests.models import Response

from database.models import Source
from services.metadata_service import MetadataService
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from utils.exceptions import ScraperError


class ExcelScraper(BaseScraper):
    """Scraper implementation for Excel workbook sources."""

    def __init__(
        self,
        source: Source,
        metadata_service: Optional[MetadataService] = None,
        **kwargs: object,
    ) -> None:
        super().__init__(source, **kwargs)
        self._metadata_service = metadata_service or MetadataService()
        self._response: Optional[Response] = None

    def fetch(self) -> bytes:
        """Download raw Excel file content from the source URL or discover candidate if HTML landing page."""
        target_url = getattr(self, "target_url", None) or self.source.source_url
        try:
            response = self.safe_request(target_url)
            self._response = response
            content_type = response.headers.get("Content-Type", "").lower()
            is_html = (
                "text/html" in content_type
                or response.content.lstrip().startswith(b"<!DOCTYPE")
                or response.content.lstrip().startswith(b"<html")
            )
            if is_html:
                from bs4 import BeautifulSoup
                import re
                from urllib.parse import urljoin
                from scrapers.discovery import filter_and_validate_candidates, rank_and_select_latest_candidate

                soup = BeautifulSoup(response.content, "html.parser")
                candidates = []
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    if not href or href.startswith("javascript") or href.startswith("#"):
                        continue
                    full_url = urljoin(target_url, href)
                    if any(full_url.lower().endswith(ext) for ext in [".xlsx", ".xls", ".csv", ".zip"]) or "download" in full_url.lower():
                        link_text = re.sub(r"\s+", " ", a.get_text(strip=True))
                        title = link_text if len(link_text) >= 4 else (getattr(self.hbs_table, "publication_name", "") or self.source.publication_name)
                        candidates.append({
                            "title": title,
                            "url": full_url,
                            "order_index": len(candidates),
                        })

                tbl_name = getattr(self.hbs_table, "table_name", None)
                pub_name = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name
                pub_target = getattr(self.hbs_table, "publication_target", None)
                pub_section = getattr(self.hbs_table, "publication_section", None)
                pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
                pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
                org_name = getattr(self.source, "organization", None)

                selected = rank_and_select_latest_candidate(
                    candidates,
                    table_name=tbl_name,
                    publication_name=pub_name,
                    publication_target=pub_target,
                    publication_section=pub_section,
                    publication_keywords=pub_keywords,
                    publication_exclude_keywords=pub_exclude,
                    organization=org_name,
                    endpoint_url=target_url,
                    source_url=self.source.source_url,
                )
                if selected:
                    doc_resp = self.safe_request(selected["url"])
                    self._response = doc_resp
                    return doc_resp.content

            return response.content
        except ScraperError:
            raise

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract metadata from raw Excel workbook bytes."""
        metadata = PublicationMetadata(source_name=self.source.source_name)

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

        metadata.file_hash = self.calculate_hash(raw_content)
        target_url = metadata.publication_url or getattr(self, "target_url", None) or self.source.source_url
        metadata.document_url = target_url
        content_type_hdr = self._response.headers.get("Content-Type", "") if self._response else ""
        metadata.content_type = content_type_hdr or ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if target_url.endswith(".xlsx") else "application/vnd.ms-excel")
        metadata.file_size = len(raw_content)
        metadata.file_name = self._metadata_service.extract_filename(target_url)
        metadata.publication_title = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name

        from scrapers.discovery import parse_period_and_years, parse_version_edition
        period, sy, ey = parse_period_and_years(metadata.publication_title or "", metadata.file_name or "")
        metadata.publication_period = period
        metadata.publication_year = ey or self._metadata_service.extract_year(
            publication_title=metadata.publication_title,
            filename=metadata.file_name,
        )
        metadata.reporting_year = metadata.publication_year
        metadata.version = parse_version_edition(metadata.publication_title or "", metadata.file_name or "")

        return metadata

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate extracted Excel metadata."""
        if metadata.http_status == 304:
            return True
        return bool(metadata.publication_title and metadata.file_hash)


class CSVScraper(ExcelScraper):
    """Scraper implementation for CSV document sources."""


__all__ = ["ExcelScraper", "CSVScraper"]
