"""Metadata normalization and enrichment services for publication metadata.

This module is responsible only for processing raw publication metadata into a
standardized, validated representation. It does not perform scraping,
database access, comparison, or notification workflows.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

from scrapers.base_scraper import PublicationMetadata
from utils.helpers import calculate_sha256, sanitize_text

logger = logging.getLogger(__name__)


class MetadataProcessingError(Exception):
    """Raised when publication metadata cannot be processed safely."""


class MetadataService:
    """Normalize and enrich publication metadata without side effects."""

    def __init__(self) -> None:
        """Initialize the metadata service with a module logger."""
        self.logger = logger

    def normalize_title(self, title: Optional[str]) -> Optional[str]:
        """Normalize publication titles by cleaning whitespace and quotes.

        Args:
            title: Raw publication title text.

        Returns:
            A normalized title string or ``None`` when no title is provided.

        Raises:
            MetadataProcessingError: If title normalization fails.
        """
        try:
            if title is None:
                return None

            cleaned = sanitize_text(title)
            if cleaned is None:
                return None

            replacements = {
                "“": '"',
                "”": '"',
                "’": "'",
                "‘": "'",
                "–": "-",
                "—": "-",
            }
            for old_value, new_value in replacements.items():
                cleaned = cleaned.replace(old_value, new_value)

            normalized = re.sub(r"\s+", " ", cleaned).strip()
            self.logger.debug("Normalized publication title: %s", normalized)
            return normalized
        except Exception as exc:  # pragma: no cover - defensive error path
            raise MetadataProcessingError("Failed to normalize publication title.") from exc

    def normalize_date(self, value: Optional[str | datetime]) -> Optional[datetime]:
        """Convert common date formats into a timezone-aware datetime object.

        Args:
            value: A raw date string or datetime object.

        Returns:
            A timezone-aware datetime instance or ``None`` when no value is provided.

        Raises:
            MetadataProcessingError: If the value cannot be parsed.
        """
        if value is None:
            return None

        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value

        if not isinstance(value, str):
            raise MetadataProcessingError("Date value must be a string or datetime object.")

        text = sanitize_text(value)
        if text is None or not text.strip():
            return None

        text = text.strip()
        self.logger.debug("Normalizing publication date: %s", text)

        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            pass

        formats = (
            "%Y-%m-%d",
            "%d-%m-%Y",
            "%d/%m/%Y",
            "%B %d, %Y",
            "%b %d, %Y",
            "%d %b %Y",
            "%d %B %Y",
        )

        for fmt in formats:
            try:
                parsed = datetime.strptime(text, fmt)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed
            except ValueError:
                continue

        try:
            parsed = parsedate_to_datetime(text)
            if parsed is None:
                raise MetadataProcessingError("Unable to parse date.")
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except Exception as exc:  # pragma: no cover - defensive error path
            raise MetadataProcessingError("Failed to normalize publication date.") from exc

    def extract_year(
        self,
        publication_title: Optional[str] = None,
        publication_date: Optional[str | datetime] = None,
        filename: Optional[str] = None,
    ) -> Optional[int]:
        """Extract a publication year from title, date, or filename.

        Args:
            publication_title: A publication title that may contain a year.
            publication_date: A raw date value or datetime instance.
            filename: A filename that may contain a year.

        Returns:
            An integer year if one is found; otherwise ``None``.
        """
        for candidate in (publication_title, filename):
            if candidate:
                match = re.search(r"\b(19|20)\d{2}\b", str(candidate))
                if match:
                    return int(match.group(0))

        if publication_date is not None:
            try:
                normalized_date = self.normalize_date(publication_date)
                if normalized_date is not None:
                    return normalized_date.year
            except MetadataProcessingError:
                self.logger.debug("Could not derive year from publication date.")

        return None

    def normalize_url(self, url: Optional[str], base_url: Optional[str] = None) -> Optional[str]:
        """Normalize a publication URL by cleaning path and fragments.

        Args:
            url: Raw publication URL.
            base_url: Optional base URL for resolving relative paths.

        Returns:
            A normalized absolute URL or ``None`` when no URL is provided.

        Raises:
            MetadataProcessingError: If URL normalization fails.
        """
        if url is None:
            return None

        try:
            cleaned = self.sanitize_text(url)
            if cleaned is None or not cleaned.strip():
                return None

            candidate = cleaned.strip()
            if base_url:
                candidate = urljoin(base_url, candidate)

            parsed = urlsplit(candidate)
            if parsed.scheme and parsed.netloc:
                path = parsed.path.rstrip("/") if parsed.path not in {"", "/"} else "/"
                normalized = urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))
            else:
                normalized = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, ""))

            self.logger.debug("Normalized publication URL: %s", normalized)
            return normalized
        except Exception as exc:  # pragma: no cover - defensive error path
            raise MetadataProcessingError("Failed to normalize publication URL.") from exc

    def extract_filename(
        self,
        url: Optional[str],
        content_disposition: Optional[str] = None,
    ) -> Optional[str]:
        """Extract a filename from Content-Disposition header or publication URL.

        Args:
            url: A publication URL.
            content_disposition: Optional Content-Disposition header string.

        Returns:
            The extracted filename or ``None`` when it cannot be determined.
        """
        # 1. Try Content-Disposition header first
        if content_disposition:
            cd_match = re.search(r'filename\*=UTF-8\'\'([^;]+)', content_disposition, re.IGNORECASE)
            if cd_match:
                from urllib.parse import unquote
                return Path(unquote(cd_match.group(1).strip('"\''))).name
            cd_match = re.search(r'filename=["\']?([^"\';]+)["\']?', content_disposition, re.IGNORECASE)
            if cd_match:
                fname = cd_match.group(1).strip()
                if fname:
                    return Path(fname).name

        if not url:
            return None

        try:
            parsed = urlsplit(url)
            if parsed.query:
                from urllib.parse import parse_qs
                qs = parse_qs(parsed.query)
                for qk in ("file", "filename", "name", "file_name", "report", "doc"):
                    if qk in qs and qs[qk] and qs[qk][0]:
                        val = qs[qk][0].strip()
                        if any(val.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"]):
                            return Path(val).name

            filename = Path(parsed.path).name
            if filename and filename not in {"", "/"}:
                return filename
            return None
        except Exception as exc:  # pragma: no cover - defensive error path
            raise MetadataProcessingError("Failed to extract filename from URL.") from exc

    def calculate_file_hash(self, payload: bytes) -> str:
        """Compute a SHA-256 hash for the provided bytes.

        Args:
            payload: Raw bytes to hash.

        Returns:
            The hexadecimal SHA-256 hash string.
        """
        if not isinstance(payload, (bytes, bytearray)):
            raise MetadataProcessingError("Payload must be bytes-like.")

        digest = calculate_sha256(bytes(payload))
        self.logger.debug("Calculated file hash: %s", digest)
        return digest

    def extract_http_headers(
        self, headers: Optional[Mapping[str, Any]]
    ) -> dict[str, Optional[str | int]]:
        """Extract useful metadata from HTTP headers.

        Args:
            headers: A mapping of header names to values.

        Returns:
            A dictionary containing normalized header metadata.
        """
        if not headers:
            return {
                "etag": None,
                "last_modified": None,
                "content_type": None,
                "content_length": None,
            }

        normalized_headers: dict[str, Optional[str | int]] = {
            "etag": None,
            "last_modified": None,
            "content_type": None,
            "content_length": None,
        }

        for key, value in headers.items():
            normalized_key = str(key).lower()
            if normalized_key == "etag" and value is not None:
                normalized_headers["etag"] = str(value)
            elif normalized_key == "last-modified" and value is not None:
                normalized_headers["last_modified"] = str(value)
            elif normalized_key == "content-type" and value is not None:
                normalized_headers["content_type"] = str(value)
            elif normalized_key == "content-length" and value is not None:
                try:
                    normalized_headers["content_length"] = int(value)
                except (TypeError, ValueError):
                    normalized_headers["content_length"] = str(value)

        self.logger.debug("Extracted HTTP headers: %s", normalized_headers)
        return normalized_headers

    def validate_metadata(self, metadata: PublicationMetadata) -> dict[str, Any]:
        """Validate the publication metadata payload.

        Args:
            metadata: Publication metadata instance to validate.

        Returns:
            A dictionary with an ``is_valid`` flag and a list of error messages.
        """
        errors: list[str] = []
        if not self.sanitize_text(metadata.publication_title):
            errors.append("publication_title is required.")
        if not self.sanitize_text(metadata.publication_url):
            errors.append("publication_url is required.")
        if metadata.publication_year is None:
            errors.append("publication_year is required.")

        return {"is_valid": not errors, "errors": errors}

    def enrich_metadata(self, metadata: PublicationMetadata) -> PublicationMetadata:
        """Populate missing metadata values where possible.

        Args:
            metadata: The metadata instance to enrich.

        Returns:
            An enriched metadata instance.
        """
        self.logger.debug("Enriching publication metadata for %s", metadata.source_name)

        metadata.publication_title = self.normalize_title(metadata.publication_title)
        metadata.publication_url = self.normalize_url(metadata.publication_url)
        if metadata.publication_date is not None:
            metadata.publication_date = self.normalize_date(metadata.publication_date)

        if metadata.publication_year is None:
            metadata.publication_year = self.extract_year(
                publication_title=metadata.publication_title,
                publication_date=metadata.publication_date,
                filename=metadata.file_name,
            )

        if not metadata.file_name:
            metadata.file_name = self.extract_filename(metadata.publication_url)

        return metadata

    def create_metadata(self, raw_values: Mapping[str, Any]) -> PublicationMetadata:
        """Build a complete PublicationMetadata object from raw values.

        Args:
            raw_values: A dictionary containing raw metadata values.

        Returns:
            A standardized PublicationMetadata instance.

        Raises:
            MetadataProcessingError: If required values are missing.
        """
        source_name = raw_values.get("source_name")
        if not source_name:
            raise MetadataProcessingError("source_name is required to create metadata.")

        publication_title = raw_values.get("publication_title") or raw_values.get("title")
        publication_url = raw_values.get("publication_url") or raw_values.get("url")
        publication_date = raw_values.get("publication_date") or raw_values.get("date")
        publication_year = raw_values.get("publication_year")
        file_name = raw_values.get("file_name")
        file_hash = raw_values.get("file_hash")
        http_status = raw_values.get("http_status")
        etag = raw_values.get("etag")
        last_modified = raw_values.get("last_modified")
        response_time_ms = raw_values.get("response_time_ms")
        status = raw_values.get("status")
        remarks = raw_values.get("remarks")
        payload = raw_values.get("content_bytes")

        if publication_year is None:
            publication_year = self.extract_year(
                publication_title=publication_title,
                publication_date=publication_date,
                filename=file_name or (self.extract_filename(str(publication_url)) if publication_url else None),
            )

        metadata = PublicationMetadata(
            source_name=str(source_name),
            publication_title=self.normalize_title(publication_title),
            publication_url=self.normalize_url(publication_url),
            publication_year=publication_year,
            publication_date=self.normalize_date(publication_date),
            file_name=file_name or self.extract_filename(str(publication_url)) if publication_url else None,
            file_hash=file_hash or (self.calculate_file_hash(payload) if payload else None),
            http_status=http_status,
            etag=etag,
            last_modified=last_modified,
            response_time_ms=response_time_ms,
            status=status,
            remarks=remarks,
        )

        self.logger.debug("Created normalized publication metadata: %s", metadata)
        return self.enrich_metadata(metadata)

    def sanitize_text(self, text: Optional[str]) -> Optional[str]:
        """Remove whitespace noise and hidden characters from text."""
        return sanitize_text(text)

    def parse_pdf_metadata(self, pdf_metadata: Optional[Mapping[str, Any]]) -> dict[str, Optional[str]]:
        """Extract useful fields from a PyMuPDF metadata dictionary.

        Args:
            pdf_metadata: Metadata mapping from a PDF document.

        Returns:
            A dictionary containing normalized PDF metadata attributes.
        """
        if not pdf_metadata:
            return {
                "title": None,
                "author": None,
                "creation_date": None,
                "mod_date": None,
                "producer": None,
            }

        normalized = {}
        for key, value in pdf_metadata.items():
            if not isinstance(key, str):
                continue
            lowered_key = key.lower()
            if lowered_key == "title":
                normalized["title"] = self.sanitize_text(str(value))
            elif lowered_key == "author":
                normalized["author"] = self.sanitize_text(str(value))
            elif lowered_key in {"creationdate", "creation_date"}:
                normalized["creation_date"] = self.sanitize_text(str(value))
            elif lowered_key in {"moddate", "mod_date"}:
                normalized["mod_date"] = self.sanitize_text(str(value))
            elif lowered_key == "producer":
                normalized["producer"] = self.sanitize_text(str(value))

        self.logger.debug("Parsed PDF metadata: %s", normalized)
        return normalized


__all__ = ["MetadataProcessingError", "MetadataService"]
