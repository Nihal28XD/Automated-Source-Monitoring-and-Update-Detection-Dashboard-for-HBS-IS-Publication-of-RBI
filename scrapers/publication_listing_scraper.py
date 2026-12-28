"""Scraper for publication listing pages where identity is represented by month + year.

Supports websites where:
- Publications lack formal publication names/titles.
- Identity is represented solely by a Month + Year (e.g., 'July 2026', 'August 2026').
- An Uploaded Date is provided as distinct availability metadata.
- Automatically determines the latest chronological publication period without hardcoded dates.
- Downloads and validates actual document artifacts (PDF, XLSX, CSV).
- Employs deterministic static HTML parsing with Playwright browser fallback for dynamic pages.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import html
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple, Sequence
import urllib.parse

from bs4 import BeautifulSoup
import requests

from config.settings import settings
from database.models import AccessMethod, HBSTable, PublicationType, Source
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from utils.exceptions import ConfigurationError, ScraperError
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Period & Date Parsing Data Structures & Helpers
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class NormalizedPeriod:
    """Structured representation of a parsed publication reporting period."""

    year: int
    month: Optional[int]
    normalized: str  # e.g., '2026-07' or '2026-27'
    raw_label: str  # e.g., 'July 2026'
    sort_key: Tuple[int, int]  # (year, month or 0)
    is_fiscal: bool = False
    raw_text: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.raw_text:
            object.__setattr__(self, "raw_text", self.raw_label)

    def __lt__(self, other: "NormalizedPeriod") -> bool:
        return self.sort_key < other.sort_key

    def __le__(self, other: "NormalizedPeriod") -> bool:
        return self.sort_key <= other.sort_key

    def __gt__(self, other: "NormalizedPeriod") -> bool:
        return self.sort_key > other.sort_key

    def __ge__(self, other: "NormalizedPeriod") -> bool:
        return self.sort_key >= other.sort_key

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, NormalizedPeriod):
            return False
        return self.sort_key == other.sort_key

    def __str__(self) -> str:
        return self.normalized


class PeriodParser:
    """Robust parser for publication periods (Month + Year, Fiscal Years, ISO dates)."""

    MONTH_MAP: Dict[str, int] = {
        "january": 1, "jan": 1,
        "february": 2, "feb": 2,
        "march": 3, "mar": 3,
        "april": 4, "apr": 4,
        "may": 5,
        "june": 6, "jun": 6,
        "july": 7, "jul": 7,
        "august": 8, "aug": 8,
        "september": 9, "sep": 9, "sept": 9,
        "october": 10, "oct": 10,
        "november": 11, "nov": 11,
        "december": 12, "dec": 12,
    }

    MONTH_NAMES: Dict[int, str] = {
        1: "January", 2: "February", 3: "March", 4: "April",
        5: "May", 6: "June", 7: "July", 8: "August",
        9: "September", 10: "October", 11: "November", 12: "December",
    }

    INVALID_TOKENS = {
        "select", "select month", "select year", "all", "all months", "all years",
        "choose", "filter", "download", "pdf", "xlsx", "csv", "view", "document",
        "action", "n/a", "none", "unknown", "null", "date", "month", "year",
        "publication date", "uploaded date", "uploaded", "created at",
    }

    REGEX_MONTH_NAME_YEAR = re.compile(
        r"(?i)\b(january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)[,\s_-]+(19\d{2}|20\d{2})\b"
    )

    REGEX_YEAR_MONTH_NAME = re.compile(
        r"(?i)\b(19\d{2}|20\d{2})[,\s_-]+(january|february|march|april|may|june|july|august|september|sept|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\b"
    )

    REGEX_ISO_YEAR_MONTH = re.compile(
        r"\b(19\d{2}|20\d{2})-(0[1-9]|1[0-2])\b"
    )

    REGEX_SLASH_MONTH_YEAR = re.compile(
        r"\b(0[1-9]|1[0-2])/(19\d{2}|20\d{2})\b"
    )

    REGEX_SLASH_YEAR_MONTH = re.compile(
        r"\b(19\d{2}|20\d{2})/(0[1-9]|1[0-2])\b"
    )

    REGEX_FISCAL_YEAR = re.compile(
        r"(?i)\b(?:FY\s*)?(19\d{2}|20\d{2})[-/](\d{2,4})\b"
    )

    @classmethod
    def is_invalid_label(cls, text: str) -> bool:
        """Return True if label represents a placeholder or non-period text."""
        if not text or not isinstance(text, str):
            return True
        cleaned = text.strip().lower()
        if cleaned in cls.INVALID_TOKENS:
            return True
        # Reject raw digit strings that are not reasonable years (e.g. '12345')
        if re.fullmatch(r"\d+", cleaned) and not (len(cleaned) == 4 and 1990 <= int(cleaned) <= 2099):
            return True
        return False

    @classmethod
    def parse(cls, text: str) -> Optional[NormalizedPeriod]:
        """Parse raw text label into a NormalizedPeriod, or None if invalid."""
        if not text or not isinstance(text, str):
            return None
        raw_text = text.strip()
        if cls.is_invalid_label(raw_text):
            return None

        # Clean noise: '(Latest)', '*', '#', brackets
        cleaned = re.sub(r"\s*\((?:latest|current)\)", "", raw_text, flags=re.IGNORECASE)
        cleaned = re.sub(r"[*#†‡]", "", cleaned).strip()

        # 1. Month Name + 4-digit Year (e.g., 'July 2026', 'Jul 2026')
        m = cls.REGEX_MONTH_NAME_YEAR.search(cleaned)
        if m:
            month_str, year_str = m.group(1).lower(), m.group(2)
            month_num = cls.MONTH_MAP.get(month_str)
            year_num = int(year_str)
            if month_num and 1990 <= year_num <= 2099:
                norm_str = f"{year_num}-{month_num:02d}"
                return NormalizedPeriod(
                    year=year_num,
                    month=month_num,
                    normalized=norm_str,
                    raw_label=raw_text,
                    sort_key=(year_num, month_num),
                    is_fiscal=False,
                )

        # 2. Year + Month Name (e.g., '2026 July')
        m = cls.REGEX_YEAR_MONTH_NAME.search(cleaned)
        if m:
            year_str, month_str = m.group(1), m.group(2).lower()
            month_num = cls.MONTH_MAP.get(month_str)
            year_num = int(year_str)
            if month_num and 1990 <= year_num <= 2099:
                norm_str = f"{year_num}-{month_num:02d}"
                return NormalizedPeriod(
                    year=year_num,
                    month=month_num,
                    normalized=norm_str,
                    raw_label=raw_text,
                    sort_key=(year_num, month_num),
                    is_fiscal=False,
                )

        # 3. ISO format: '2026-07'
        m = cls.REGEX_ISO_YEAR_MONTH.search(cleaned)
        if m:
            year_num = int(m.group(1))
            month_num = int(m.group(2))
            norm_str = f"{year_num}-{month_num:02d}"
            return NormalizedPeriod(
                year=year_num,
                month=month_num,
                normalized=norm_str,
                raw_label=raw_text,
                sort_key=(year_num, month_num),
                is_fiscal=False,
            )

        # 4. Slash MM/YYYY: '07/2026'
        m = cls.REGEX_SLASH_MONTH_YEAR.search(cleaned)
        if m:
            month_num = int(m.group(1))
            year_num = int(m.group(2))
            norm_str = f"{year_num}-{month_num:02d}"
            return NormalizedPeriod(
                year=year_num,
                month=month_num,
                normalized=norm_str,
                raw_label=raw_text,
                sort_key=(year_num, month_num),
                is_fiscal=False,
            )

        # 5. Slash YYYY/MM: '2026/07'
        m = cls.REGEX_SLASH_YEAR_MONTH.search(cleaned)
        if m:
            year_num = int(m.group(1))
            month_num = int(m.group(2))
            norm_str = f"{year_num}-{month_num:02d}"
            return NormalizedPeriod(
                year=year_num,
                month=month_num,
                normalized=norm_str,
                raw_label=raw_text,
                sort_key=(year_num, month_num),
                is_fiscal=False,
            )

        # 6. Fiscal year: 'FY 2026-27' or '2026-27'
        m = cls.REGEX_FISCAL_YEAR.search(cleaned)
        if m:
            start_y = int(m.group(1))
            end_s = m.group(2)
            if len(end_s) == 2:
                end_y = int(str(start_y)[:2] + end_s)
                if end_y == start_y + 1 or end_y == (start_y % 100) + 1:
                    norm_str = f"{start_y}-{end_s}"
                    return NormalizedPeriod(
                        year=start_y,
                        month=13,  # fiscal marker sorted after month 12 of start_y
                        normalized=norm_str,
                        raw_label=raw_text,
                        sort_key=(start_y, 13),
                        is_fiscal=True,
                    )
            elif len(end_s) == 4:
                end_y = int(end_s)
                if end_y == start_y + 1:
                    norm_str = f"{start_y}-{end_y % 100:02d}"
                    return NormalizedPeriod(
                        year=start_y,
                        month=13,
                        normalized=norm_str,
                        raw_label=raw_text,
                        sort_key=(start_y, 13),
                        is_fiscal=True,
                    )

        return None

    @classmethod
    def find_latest_period(cls, labels: Sequence[str]) -> Optional[NormalizedPeriod]:
        """Parse multiple labels and return the chronologically latest NormalizedPeriod."""
        valid_periods: List[NormalizedPeriod] = []
        for lbl in labels:
            parsed = cls.parse(lbl)
            if parsed is not None:
                valid_periods.append(parsed)
        if not valid_periods:
            return None
        valid_periods.sort(reverse=True)
        return valid_periods[0]


class UploadedDateParser:
    """Parser for uploaded/release dates associated with publication listings."""

    DATE_FORMATS = [
        "%d-%b-%Y",   # 05-Jun-2026, 06-Aug-2026, 08-Sep-2026
        "%d-%B-%Y",   # 05-June-2026
        "%Y-%m-%d",   # 2026-08-06
        "%d/%m/%Y",   # 06/08/2026
        "%d-%m-%Y",   # 06-08-2026
        "%b %d, %Y",  # Aug 06, 2026
        "%B %d, %Y",  # August 06, 2026
        "%b %d %Y",   # Aug 06 2026
        "%B %d %Y",   # August 06 2026
        "%d %b %Y",   # 06 Aug 2026
        "%d %B %Y",   # 06 August 2026
        "%d %b, %Y",  # 06 Aug, 2026
        "%d %B, %Y",  # 06 August, 2026
    ]

    DATE_REGEX = re.compile(
        r"(?i)\b\d{1,2}[-/\s](?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|[a-z]+|\d{1,2})[-/\s]\d{4}\b|"
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|[a-z]+)\s+\d{1,2},?\s+\d{4}\b|"
        r"\b\d{4}[-/\s]\d{1,2}[-/\s]\d{1,2}\b"
    )

    @classmethod
    def parse(cls, text: str) -> Optional[Tuple[str, datetime]]:
        """Parse raw text into (normalized_iso_string, datetime_object)."""
        if not text or not isinstance(text, str):
            return None
        cleaned = text.strip()
        for fmt in cls.DATE_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                if 1990 <= dt.year <= 2099:
                    return dt.strftime("%Y-%m-%d"), dt
            except ValueError:
                pass

        m = cls.DATE_REGEX.search(cleaned)
        if not m:
            return None
        candidate = m.group(0).strip()
        for fmt in cls.DATE_FORMATS:
            try:
                dt = datetime.strptime(candidate, fmt)
                if 1990 <= dt.year <= 2099:
                    return dt.strftime("%Y-%m-%d"), dt
            except ValueError:
                continue
        return None


@dataclass
class PublicationEntry:
    """A discovered publication candidate row/item from the listing page."""

    period: NormalizedPeriod
    uploaded_date_raw: Optional[str] = None
    uploaded_date_iso: Optional[str] = None
    uploaded_date_dt: Optional[datetime] = None
    document_url: Optional[str] = None
    artifact_bytes: Optional[bytes] = None
    artifact_hash: Optional[str] = None
    artifact_type: Optional[str] = None
    row_text: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Document Artifact Validation Helper
# ─────────────────────────────────────────────────────────────────────────────

def validate_document_artifact(
    content: Optional[bytes],
    mime_type: Optional[str] = None,
    filename: Optional[str] = None,
) -> Tuple[bool, str, Optional[str]]:
    """Validate that downloaded bytes represent a genuine data document (PDF, XLSX, CSV)."""
    if not content or len(content) == 0:
        return False, "EMPTY", "Downloaded artifact is empty (0 bytes). Empty payload received."

    mime = (mime_type or "").lower()
    fn = (filename or "").lower()
    stripped = content.lstrip()

    # 1. Inspect actual binary signatures FIRST before trusting Content-Type headers.
    #    HTML wrappers/redirects can leave stale 'text/html' or 'text/csv' mime hints even
    #    when the final payload bytes are a genuine PDF or Office workbook.
    if stripped.startswith(b"%PDF-"):
        return True, "PDF", None

    if stripped.startswith(b"PK\x03\x04"):
        if fn.endswith(".docx") or "wordprocessingml" in mime or "msword" in mime:
            return True, "DOCX", None
        if fn.endswith(".xlsx") or "spreadsheetml" in mime or "excel" in mime:
            return True, "XLSX", None
        if b"word/" in stripped[:2000]:
            return True, "DOCX", None
        if b"xl/" in stripped[:2000]:
            return True, "XLSX", None
        return True, "ZIP", None

    if stripped.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if fn.endswith(".doc") or "msword" in mime:
            return True, "DOC", None
        return True, "XLS", None

    # 2. Reject actual HTML landing/error pages (even if Content-Type claims PDF/XLSX)
    is_html = (
        stripped.startswith(b"<!doctype")
        or stripped.startswith(b"<!DOCTYPE")
        or stripped.startswith(b"<html")
        or stripped.startswith(b"<HTML")
        or stripped.startswith(b"<body")
        or stripped.startswith(b"<head")
        or "text/html" in mime
    )
    if is_html:
        return False, "HTML", "Artifact is an HTML page rather than a downloadable data document."

    if fn.endswith(".pdf") or "application/pdf" in mime:
        return False, "INVALID_PDF", "Expected PDF binary signature (%PDF-) but received invalid content."

    if fn.endswith((".xlsx", ".xls", ".docx")) or "spreadsheetml" in mime or "ms-excel" in mime:
        return False, "INVALID_EXCEL", "Expected Excel/Office binary signature but received invalid or corrupt content."

    # 4. Reject JSON and XML payloads before CSV inspection
    if (
        "json" in mime
        or stripped.startswith((b"{", b"["))
    ):
        return False, "UNSUPPORTED_FORMAT", "Downloaded content is text/XML/JSON rather than a supported PDF, Excel, or CSV document."

    if (
        "xml" in mime
        or stripped.startswith((b"<?xml", b"<rss", b"<feed", b"<soap", b"<xml"))
        or (stripped.startswith(b"<") and b">" in stripped[:256])
    ):
        return False, "UNSUPPORTED_FORMAT", "Downloaded content is text/XML/JSON rather than a supported PDF, Excel, or CSV document."

    # 5. CSV validation (structural parsing via Python csv module)
    is_csv_hint = fn.endswith(".csv") or "csv" in mime
    is_text_hint = is_csv_hint or "text/plain" in mime or "text/" in mime or not mime
    if is_text_hint:
        if b"\x00" in content[:4096]:
            if is_csv_hint:
                return False, "INVALID_CSV", "Expected CSV document but received binary content."
            return True, "BINARY", None

        decoded_text: Optional[str] = None
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                decoded_text = content.decode(enc)
                break
            except UnicodeDecodeError:
                continue

        if decoded_text is None:
            if is_csv_hint:
                return False, "INVALID_CSV", "Expected CSV document but text decoding failed."
            return False, "UNSUPPORTED_FORMAT", "Downloaded content is text/XML/JSON rather than a supported PDF, Excel, or CSV document."

        text_stripped = decoded_text.lstrip()
        if text_stripped.startswith(("{", "[", "<")):
            return False, "UNSUPPORTED_FORMAT", "Downloaded content is text/XML/JSON rather than a supported PDF, Excel, or CSV document."

        try:
            import csv
            import io

            rows = [r for r in csv.reader(io.StringIO(decoded_text)) if any(c.strip() for c in r)]
            # Fallback to Sniffer for semicolon/tab-delimited CSVs when comma yields only 1 column
            if rows and max(len(r) for r in rows) < 2 and is_csv_hint:
                try:
                    dialect = csv.Sniffer().sniff(decoded_text[:4096], delimiters=",;\t|")
                    rows = [r for r in csv.reader(io.StringIO(decoded_text), dialect) if any(c.strip() for c in r)]
                except csv.Error:
                    pass

            multi_col_rows = [r for r in rows if sum(1 for c in r if c.strip()) >= 2 or len(r) >= 2]
            has_tabular_csv = len(rows) >= 2 and len(multi_col_rows) >= 2
            if has_tabular_csv:
                return True, "CSV", None
        except Exception:
            pass

        if is_csv_hint:
            return False, "INVALID_CSV", "Expected CSV document but received empty or malformed CSV content."

    # Reject plain-text / unrecognized payloads rather than accepting arbitrary corrupt blobs
    if "text/plain" in mime or "application/json" in mime or stripped.startswith((b"{", b"[", b"<")):
        return False, "UNSUPPORTED_FORMAT", "Downloaded content is text/XML/JSON rather than a supported PDF, Excel, or CSV document."

    return True, "BINARY", None


# ─────────────────────────────────────────────────────────────────────────────
# Dynamic Dropdown & Section Discovery
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SectionOption:
    """Discovered publication section / category dropdown option."""

    name: str  # Display label, normalized whitespace/entities
    raw_text: str  # Original option text
    value: str  # Option value attribute or URL
    select_name: Optional[str] = None
    form_action: Optional[str] = None
    form_method: str = "GET"
    extra_form_data: Dict[str, str] = field(default_factory=dict)
    ajax_url: Optional[str] = None
    data_attrs: Dict[str, str] = field(default_factory=dict)


def normalize_section_label(text: str) -> str:
    """Normalize a section name for exact, non-fuzzy comparison.

    Handles HTML entities (&amp;, &nbsp;), repeated spaces, and case differences.
    """
    if not text or not isinstance(text, str):
        return ""
    unescaped = html.unescape(text)
    cleaned = re.sub(r"[\s\u00a0]+", " ", unescaped).strip().lower()
    return cleaned


INVALID_SECTION_TOKENS = {
    "",
    "select",
    "-- select --",
    "--- select ---",
    "select category",
    "select section",
    "select report",
    "select publication",
    "choose",
    "choose category",
    "choose section",
    "all",
    "all categories",
    "all sections",
    "all reports",
    "filter",
    "filter by",
    "none",
    "n/a",
    "null",
}


def is_placeholder_section(text: str) -> bool:
    """Return True if text is a placeholder / prompt dropdown option."""
    if not text or not isinstance(text, str):
        return True
    cleaned = normalize_section_label(text).strip(". ")
    if cleaned in INVALID_SECTION_TOKENS or cleaned == "choose":
        return True
    if cleaned.startswith("--") and cleaned.endswith("--"):
        return True
    if cleaned.startswith(("select ", "choose ", "please select", "filter")):
        return True
    return False


def discover_sections(soup: BeautifulSoup, base_url: str = "") -> List[SectionOption]:
    """Inspect page structure dynamically and discover available section/category options from dropdowns.

    DO NOT use hardcoded section lists. Discovers live options from:
    1. <select> elements and their child <option> tags
    2. Custom dropdowns (.dropdown-menu, .dropdown-item, etc.)
    3. Embedded JSON / JavaScript objects containing category/section arrays
    """
    discovered: List[SectionOption] = []
    seen_names: set[str] = set()

    # 1. Standard <select> dropdowns
    selects = soup.find_all("select")
    for sel in selects:
        sel_name = sel.get("name") or sel.get("id") or "category"
        # Find enclosing form if present
        parent_form = sel.find_parent("form")
        form_action = None
        form_method = "GET"
        extra_form_data: Dict[str, str] = {}
        if parent_form:
            raw_action = parent_form.get("action", "")
            form_action = urllib.parse.urljoin(base_url, raw_action) if base_url else raw_action
            form_method = (parent_form.get("method") or "GET").upper()
            for inp in parent_form.find_all("input"):
                inp_name = inp.get("name")
                if inp_name and inp_name != sel_name:
                    extra_form_data[inp_name] = inp.get("value", "")

        for opt in sel.find_all("option"):
            raw_txt = opt.get_text()
            clean_txt = re.sub(r"[\s\u00a0]+", " ", html.unescape(raw_txt)).strip()
            if is_placeholder_section(clean_txt):
                continue
            norm_key = clean_txt.lower()
            if norm_key in seen_names:
                continue
            seen_names.add(norm_key)

            val = opt.get("value", clean_txt).strip()
            ajax_url = opt.get("data-url") or opt.get("data-href") or opt.get("data-target")
            data_attrs = {k: v for k, v in opt.attrs.items() if k.startswith("data-")}

            discovered.append(
                SectionOption(
                    name=clean_txt,
                    raw_text=raw_txt,
                    value=val,
                    select_name=sel_name,
                    form_action=form_action,
                    form_method=form_method,
                    extra_form_data=extra_form_data,
                    ajax_url=ajax_url,
                    data_attrs=data_attrs,
                )
            )

    # 2. Custom dropdowns (Bootstrap, UI components, Nav tabs)
    custom_items = soup.select(
        ".dropdown-menu a, .dropdown-menu .dropdown-item, .select-options li, ul.dropdown-list li, "
        "ul.nav-tabs a, .nav-tabs li a, [role='tablist'] a, ul.nav a, ul.tabs a"
    )
    for item in custom_items:
        raw_txt = item.get_text()
        clean_txt = re.sub(r"[\s\u00a0]+", " ", html.unescape(raw_txt)).strip()
        if is_placeholder_section(clean_txt):
            continue
        norm_key = clean_txt.lower()
        if norm_key in seen_names:
            continue
        seen_names.add(norm_key)

        val = item.get("data-value") or item.get("href") or clean_txt
        ajax_url = item.get("data-url") or item.get("data-href") or (
            item.get("href") if item.get("href") and not item.get("href").startswith("#") else None
        )
        data_attrs = {k: v for k, v in item.attrs.items() if k.startswith("data-")}

        discovered.append(
            SectionOption(
                name=clean_txt,
                raw_text=raw_txt,
                value=str(val).strip(),
                ajax_url=ajax_url,
                data_attrs=data_attrs,
            )
        )

    # 3. Embedded JSON in <script> tags defining categories or sections
    for script in soup.find_all("script"):
        script_text = script.string or ""
        if not script_text:
            continue
        matches = re.findall(r'(?:sections|categories|reportTypes|sectionsList)\s*[:=]\s*(\[[^\]]+\])', script_text, re.IGNORECASE)
        for m in matches:
            try:
                parsed = json.loads(m)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, str):
                            clean_txt = re.sub(r"[\s\u00a0]+", " ", item).strip()
                            if not is_placeholder_section(clean_txt) and clean_txt.lower() not in seen_names:
                                seen_names.add(clean_txt.lower())
                                discovered.append(SectionOption(name=clean_txt, raw_text=item, value=clean_txt))
                        elif isinstance(item, dict):
                            name_val = item.get("name") or item.get("title") or item.get("label") or item.get("section")
                            val_val = item.get("id") or item.get("value") or name_val
                            if name_val and not is_placeholder_section(str(name_val)):
                                clean_txt = re.sub(r"[\s\u00a0]+", " ", str(name_val)).strip()
                                if clean_txt.lower() not in seen_names:
                                    seen_names.add(clean_txt.lower())
                                    discovered.append(SectionOption(name=clean_txt, raw_text=str(name_val), value=str(val_val)))
            except Exception:
                pass

    return discovered


# ─────────────────────────────────────────────────────────────────────────────
# Publication Listing Scraper Class
# ─────────────────────────────────────────────────────────────────────────────

class PublicationListingScraper(BaseScraper):
    """Scraper targeting publication listing tables and feeds identified by Month + Year."""

    def __init__(
        self,
        source: Source,
        target_url: Optional[str] = None,
        hbs_table: Optional[HBSTable] = None,
        timeout_seconds: int = 30,
        allow_browser: bool = False,
        browser_timeout_ms: int = 45000,
        dry_run: bool = False,
        landing_content: Optional[Any] = None,
        preferred_language: str = "English",
        language_handling: str = "AUTO",
        **kwargs: Any,
    ) -> None:
        super().__init__(source, target_url=target_url, hbs_table=hbs_table, timeout_seconds=timeout_seconds, **kwargs)
        self.hbs_table = hbs_table
        self.target_url = (
            target_url
            or (getattr(hbs_table, "monitoring_endpoint_url", None) if hbs_table else None)
            or getattr(source, "source_url", "")
        )
        self.timeout_seconds = timeout_seconds
        self.allow_browser = False  # Browser automation strictly disabled (Requirement 2)
        self.browser_timeout_ms = browser_timeout_ms
        self.dry_run = dry_run
        self.landing_content = landing_content if landing_content is not None else kwargs.get("landing_content")
        self.preferred_language = (
            preferred_language
            or getattr(hbs_table, "preferred_language", None)
            or getattr(source, "preferred_language", None)
            or "English"
        )
        self.language_handling = (
            language_handling
            or getattr(hbs_table, "language_handling", None)
            or getattr(source, "language_handling", None)
            or "AUTO"
        )

        # Deep-copy table-level configuration to prevent mutable bleed across tables
        raw_config: Dict[str, Any] = {}
        if hbs_table and hasattr(hbs_table, "get_publication_parameters"):
            raw_config = hbs_table.get_publication_parameters()
        elif hbs_table and hasattr(hbs_table, "get_dashboard_parameters"):
            raw_config = hbs_table.get_dashboard_parameters()
        self.config: Dict[str, Any] = copy.deepcopy(raw_config) if raw_config else {}

        self.discovered_sections: List[SectionOption] = []
        self.matched_section: Optional[SectionOption] = None
        self.discovered_sections_count: int = 0
        self.discovered_entries: List[PublicationEntry] = []
        self.selected_entry: Optional[PublicationEntry] = None
        self.downloaded_artifact_bytes: Optional[bytes] = None
        self.downloaded_artifact_hash: Optional[str] = None
        self.downloaded_artifact_type: Optional[str] = None
        self.execution_status: str = "INITIALIZED"
        self.execution_remarks: Optional[str] = None
        self._adapter_diagnostics: Optional[Dict[str, Any]] = None

    def _row_matches_category(self, row: Any, cat_clean: str, page_has_row_level_category: bool) -> bool:
        """Check whether a row belongs to the target category/section."""
        if not cat_clean:
            return True

        cat_sel = self.config.get("category_selector")
        if cat_sel:
            el = row.select_one(cat_sel)
            if el:
                return cat_clean in el.get_text(separator=" ", strip=True).lower()

        row_text_l = row.get_text(separator=" ", strip=True).lower()
        if cat_clean in row_text_l:
            return True

        if page_has_row_level_category:
            # If some rows explicitly contain categories, rows without it are not in this category
            return False

        # Check enclosing table/section/card container and preceding headings
        curr = row.parent
        depth = 0
        while curr and depth < 6:
            for tag in ["h1", "h2", "h3", "h4", "h5", "h6", "caption", "th", ".card-title", ".section-title"]:
                for h in curr.select(tag):
                    if cat_clean in h.get_text(strip=True).lower():
                        return True
            attrs_str = f"{curr.get('id', '')} {curr.get('class', '')} {curr.get('aria-label', '')}".lower()
            if cat_clean in attrs_str:
                return True
            curr = curr.parent
            depth += 1

        return False

    def _extract_entries_from_soup(
        self,
        soup: BeautifulSoup,
        base_url: str,
        is_section_filtered: bool = False,
    ) -> List[PublicationEntry]:
        """Extract publication entries from a parsed BeautifulSoup document."""
        entries: List[PublicationEntry] = []

        category_filter = (
            self.config.get("category")
            or self.config.get("publication_section")
            or getattr(self.hbs_table, "publication_section", None)
        )
        cat_clean = category_filter.strip().lower() if category_filter else ""

        # 1. Configured selectors
        container_sel = (
            self.config.get("listing_container_selector")
            or self.config.get("container_selector")
            or self.config.get("row_selector")
        )
        pub_date_sel = (
            self.config.get("publication_date_selector")
            or (self.config.get("publication_date", {}) if isinstance(self.config.get("publication_date"), dict) else {}).get("selector")
        )
        up_date_sel = (
            self.config.get("uploaded_date_selector")
            or (self.config.get("uploaded_date", {}) if isinstance(self.config.get("uploaded_date"), dict) else {}).get("selector")
        )
        doc_link_sel = (
            self.config.get("document_link_selector")
            or (self.config.get("document", {}) if isinstance(self.config.get("document"), dict) else {}).get("selector")
        )

        # Candidate row containers
        rows = []
        if container_sel:
            rows = soup.select(container_sel)
        if not rows:
            rows = soup.select("table tbody tr")
        if not rows:
            rows = soup.select("table tr")
        if not rows:
            rows = soup.select(".publication-item, .publication-row, .pub-card, .pub-item, .list-group-item, li")

        page_has_row_level_cat = bool(cat_clean and any(cat_clean in r.get_text(separator=" ", strip=True).lower() for r in rows))
        has_dropdowns = bool(self.discovered_sections)
        is_dedicated_page = is_section_filtered or (not has_dropdowns and not page_has_row_level_cat)

        for row in rows:
            row_text = row.get_text(separator=" ", strip=True)

            # Skip table header rows
            if row.find("th") and not row.find("td"):
                continue

            # Category / Section filtering (Requirement 18 & 19)
            if cat_clean and not is_dedicated_page and not self._row_matches_category(row, cat_clean, page_has_row_level_cat):
                continue

            # A. Extract publication period
            period: Optional[NormalizedPeriod] = None
            if pub_date_sel:
                el = row.select_one(pub_date_sel)
                if el:
                    period = PeriodParser.parse(el.get_text(strip=True))

            if not period:
                # Search cell by cell
                cells = row.find_all(["td", "span", "div", "p"])
                for cell in cells:
                    parsed = PeriodParser.parse(cell.get_text(strip=True))
                    if parsed:
                        period = parsed
                        break

            if not period:
                # Fallback to entire row text regex match
                period = PeriodParser.parse(row_text)

            if not period:
                continue

            # B. Extract uploaded date
            up_raw: Optional[str] = None
            up_iso: Optional[str] = None
            up_dt: Optional[datetime] = None

            if up_date_sel:
                el = row.select_one(up_date_sel)
                if el:
                    up_raw = el.get_text(strip=True)
                    parsed_up = UploadedDateParser.parse(up_raw)
                    if parsed_up:
                        up_iso, up_dt = parsed_up

            if not up_iso:
                # Check other cells in the row
                cells = row.find_all(["td", "span", "div", "p"])
                for cell in cells:
                    c_text = cell.get_text(strip=True)
                    if c_text == period.raw_label or c_text == period.normalized:
                        continue
                    parsed_up = UploadedDateParser.parse(c_text)
                    if parsed_up:
                        up_raw = c_text
                        up_iso, up_dt = parsed_up
                        break

            # C. Extract document link
            doc_url: Optional[str] = None
            if doc_link_sel:
                link_el = row.select_one(doc_link_sel)
                if link_el and link_el.get("href"):
                    doc_url = urllib.parse.urljoin(base_url, link_el["href"])

            if not doc_url:
                # Search all <a> tags inside row
                links = row.find_all("a", href=True)
                # Prioritize links matching document extensions
                for a in links:
                    href = a["href"].strip()
                    if not href or href.startswith("javascript:") or href == "#":
                        continue
                    href_l = href.lower()
                    if any(ext in href_l for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", "/download", "/getfile"]):
                        doc_url = urllib.parse.urljoin(base_url, href)
                        break
                if not doc_url and links:
                    # Take first valid external/internal link
                    for a in links:
                        href = a["href"].strip()
                        if href and not href.startswith("javascript:") and href != "#":
                            doc_url = urllib.parse.urljoin(base_url, href)
                            break

            entries.append(
                PublicationEntry(
                    period=period,
                    uploaded_date_raw=up_raw,
                    uploaded_date_iso=up_iso,
                    uploaded_date_dt=up_dt,
                    document_url=doc_url,
                    row_text=row_text,
                )
            )

        return entries

    def _discover_pagination_urls(self, soup: BeautifulSoup, current_url: str) -> List[str]:
        """Discover next page or paginated listing URLs."""
        next_urls: List[str] = []
        # Check rel="next"
        next_link = soup.find("a", rel=re.compile(r"next", re.IGNORECASE), href=True)
        if next_link and next_link["href"]:
            next_urls.append(urllib.parse.urljoin(current_url, next_link["href"]))

        # Check pagination links with text 'Next', '>', '»'
        for a in soup.find_all("a", href=True):
            t = a.get_text(strip=True).lower()
            if t in ("next", ">", "»", "next >", "next »"):
                u = urllib.parse.urljoin(current_url, a["href"])
                if u not in next_urls and u != current_url:
                    next_urls.append(u)

        return next_urls

    def _download_document_artifact(self, document_url: str) -> Tuple[Optional[bytes], Optional[str], Optional[str], Optional[str]]:
        """Download document artifact from resolved URL, validate bytes, and calculate SHA-256."""
        self.logger.info("Downloading publication artifact from %s...", document_url)
        try:
            headers = {"User-Agent": self.user_agent}
            resp = self.http_client.get(
                document_url,
                headers=headers,
                timeout=self.timeout_seconds,
                stream=True,
            )
            if resp.status_code != 200:
                err = f"Failed to download document: HTTP {resp.status_code}"
                self.logger.warning(err)
                return None, None, None, err

            content_bytes = resp.content
            content_type = resp.headers.get("Content-Type", "")
            disposition = resp.headers.get("Content-Disposition", "")
            filename = ""
            if "filename=" in disposition:
                filename = disposition.split("filename=")[-1].strip('"\' ')

            is_valid, art_type, err_reason = validate_document_artifact(
                content=content_bytes,
                mime_type=content_type,
                filename=filename or document_url.split("/")[-1].split("?")[0],
            )
            if not is_valid:
                self.logger.warning("Artifact validation rejected: %s", err_reason)
                return None, None, None, err_reason

            expected_type = (self.config.get("artifact_type") or "PDF").upper()
            if expected_type == "PDF" and art_type != "PDF":
                err = f"Expected PDF document artifact, but received {art_type} (Content-Type: {content_type})"
                self.logger.warning("Artifact validation rejected: %s", err)
                return None, None, None, err
            elif expected_type in ("XLSX", "EXCEL") and art_type not in ("XLSX", "XLS"):
                err = f"Expected Excel document artifact, but received {art_type}"
                self.logger.warning("Artifact validation rejected: %s", err)
                return None, None, None, err
            elif expected_type == "CSV" and art_type != "CSV":
                err = f"Expected CSV document artifact, but received {art_type}"
                self.logger.warning("Artifact validation rejected: %s", err)
                return None, None, None, err

            sha256_hash = calculate_sha256(content_bytes)
            return content_bytes, sha256_hash, art_type, None
        except Exception as exc:
            err = f"Exception downloading document artifact: {exc}"
            self.logger.exception(err)
            return None, None, None, err

    def fetch_via_static_html(self, target_url: str) -> Tuple[bytes, List[PublicationEntry]]:
        """Attempt discovery and artifact download using static HTML request."""
        self.logger.info("Accessing publication listing via static HTML on %s...", target_url)
        headers = {"User-Agent": self.user_agent}
        resp = self.http_client.get(target_url, headers=headers, timeout=self.timeout_seconds)
        if resp.status_code != 200:
            raise ScraperError(f"HTTP {resp.status_code} while fetching listing page {target_url}")

        raw_html = resp.content
        soup = BeautifulSoup(raw_html, "html.parser")
        entries = self._extract_entries_from_soup(soup, base_url=target_url)

        # Handle pagination if configured or detected
        pagination_urls = self._discover_pagination_urls(soup, current_url=target_url)
        if pagination_urls and len(entries) > 0:
            # Check if sorted newest-first
            is_newest_first = len(entries) >= 2 and entries[0].period >= entries[-1].period
            # If not explicitly newest-first or site traversal required, fetch next page
            if not is_newest_first:
                for next_url in pagination_urls[:2]:  # Limit pagination depth
                    try:
                        p_resp = self.http_client.get(next_url, headers=headers, timeout=self.timeout_seconds)
                        if p_resp.status_code == 200:
                            p_soup = BeautifulSoup(p_resp.content, "html.parser")
                            p_entries = self._extract_entries_from_soup(p_soup, base_url=next_url)
                            entries.extend(p_entries)
                    except Exception as p_err:
                        self.logger.debug("Pagination fetch error for %s: %s", next_url, p_err)

        return raw_html, entries

    def _extract_entries_from_json(self, data: Any, base_url: str, category: Optional[str] = None) -> List[PublicationEntry]:
        """Extract publication entries from JSON payload."""
        items: List[Any] = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for k in ["data", "reports", "publications", "items", "results", "records", "rows"]:
                if isinstance(data.get(k), list):
                    items = data[k]
                    break
            if not items:
                items = [data]

        entries: List[PublicationEntry] = []
        cat_clean = category.strip().lower() if category else ""

        for item in items:
            if not isinstance(item, dict):
                continue

            # Category check if present in item
            item_cat = str(item.get("category") or item.get("section") or item.get("type") or "").strip().lower()
            if cat_clean and item_cat and cat_clean not in item_cat:
                continue

            # Candidate labels for period
            period: Optional[NormalizedPeriod] = None
            for key in ["title", "month", "period", "name", "label", "publication_period", "report_month", "date"]:
                val = item.get(key)
                if val:
                    period = PeriodParser.parse(str(val))
                    if period:
                        break

            if not period:
                continue

            # Upload date
            up_raw: Optional[str] = None
            up_iso: Optional[str] = None
            up_dt: Optional[datetime] = None
            for key in ["uploaded_date", "upload_date", "created_at", "published_date", "release_date"]:
                val = item.get(key)
                if val:
                    up_raw = str(val)
                    parsed_up = UploadedDateParser.parse(up_raw)
                    if parsed_up:
                        up_iso, up_dt = parsed_up
                        break

            # Document URL
            doc_url: Optional[str] = None
            for key in ["url", "download_url", "document_url", "file_url", "pdf_url", "link", "download", "href"]:
                val = item.get(key)
                if val and isinstance(val, str) and not val.startswith("javascript:") and val != "#":
                    doc_url = urllib.parse.urljoin(base_url, val)
                    break

            entries.append(
                PublicationEntry(
                    period=period,
                    uploaded_date_raw=up_raw,
                    uploaded_date_iso=up_iso,
                    uploaded_date_dt=up_dt,
                    document_url=doc_url,
                    row_text=json.dumps(item),
                )
            )

        return entries

    def _fetch_section_entries(self, section: SectionOption, parent_soup: BeautifulSoup) -> List[PublicationEntry]:
        """Fetch and parse publication entries for a dynamically selected dropdown section without browser automation."""
        headers = {"User-Agent": self.user_agent}
        resp = None

        # 1. Option has direct AJAX / resource URL
        if section.ajax_url:
            target = urllib.parse.urljoin(self.target_url, section.ajax_url)
            try:
                resp = self.http_client.get(target, headers=headers, timeout=self.timeout_seconds)
            except Exception as exc:
                self.logger.debug("AJAX section fetch error for %s: %s", target, exc)

        # 2. Form submission replay (POST / GET)
        if (resp is None or resp.status_code != 200) and section.form_action:
            action_url = urllib.parse.urljoin(self.target_url, section.form_action)
            payload = dict(section.extra_form_data)
            payload[section.select_name or "category"] = section.value
            try:
                if section.form_method == "POST":
                    resp = self.http_client.post(action_url, data=payload, headers=headers, timeout=self.timeout_seconds)
                else:
                    resp = self.http_client.get(action_url, params=payload, headers=headers, timeout=self.timeout_seconds)
            except Exception as exc:
                self.logger.debug("Form section fetch error for %s: %s", action_url, exc)

        # 3. Detect AJAX URL from page scripts
        if resp is None or resp.status_code != 200:
            for s in parent_soup.find_all("script"):
                st = s.string or ""
                m = re.search(r'(?:url|endpoint|action)\s*[:=]\s*[\'"]([^\'"]*(?:report|publication|bulletin|section|category|data)[^\'"]*)[\'"]', st, re.IGNORECASE)
                if m:
                    ep = urllib.parse.urljoin(self.target_url, m.group(1))
                    try:
                        p_name = section.select_name or "category"
                        resp = self.http_client.get(ep, params={p_name: section.value}, headers=headers, timeout=self.timeout_seconds)
                        if resp.status_code == 200:
                            break
                    except Exception:
                        pass

        # 4. Standard query parameter replay on target_url
        if resp is None or resp.status_code != 200:
            param_name = section.select_name or "category"
            try:
                resp = self.http_client.get(self.target_url, params={param_name: section.value}, headers=headers, timeout=self.timeout_seconds)
            except Exception as exc:
                self.logger.debug("Standard query param section fetch error: %s", exc)

        if resp is None or resp.status_code != 200:
            return []

        # Parse response content: JSON vs HTML
        c_type = resp.headers.get("Content-Type", "").lower()
        content = resp.content.strip()
        if "application/json" in c_type or content.startswith(b"{") or content.startswith(b"["):
            try:
                json_data = resp.json()
                return self._extract_entries_from_json(json_data, base_url=resp.url or self.target_url, category=section.name)
            except Exception:
                pass

        soup = BeautifulSoup(resp.content, "html.parser")
        return self._extract_entries_from_soup(soup, base_url=resp.url or self.target_url, is_section_filtered=True)

    def fetch(self, dry_run: bool = False) -> bytes:
        """Execute publication listing discovery, select latest period, and download artifact bytes."""
        if dry_run:
            self.dry_run = True
        if not self.target_url:
            raise ConfigurationError(
                f"Missing target URL for {getattr(self.hbs_table, 'table_number', self.source.source_name)}"
            )

        if self.landing_content is not None:
            raw_html = self.landing_content if isinstance(self.landing_content, bytes) else self.landing_content.encode("utf-8")
        else:
            pref_lang = getattr(self.hbs_table, "preferred_language", None) or getattr(self.source, "preferred_language", None) or self.preferred_language or "English"
            lang_handling = getattr(self.hbs_table, "language_handling", None) or getattr(self.source, "language_handling", None) or self.language_handling or "AUTO"

            if (lang_handling and lang_handling.upper() == "AUTO") or pref_lang:
                from scrapers.language_resolver import get_language_resolver
                resolver = get_language_resolver()
                lang_res = resolver.resolve_to_english(
                    url=self.target_url,
                    http_client=self.http_client,
                    preferred_language=pref_lang,
                    language_handling=lang_handling,
                    source=self.source,
                    table=self.hbs_table,
                )
                if lang_res.status == "LANGUAGE_SWITCH_FAILED":
                    self.execution_status = "LANGUAGE_SWITCH_FAILED"
                    self.execution_remarks = lang_res.error_message or f"LANGUAGE_SWITCH_FAILED: English language switch failed for '{getattr(self.hbs_table, 'table_number', self.source.source_name)}'."
                    self.logger.warning(self.execution_remarks)
                    return b""
                if lang_res.content:
                    raw_html = lang_res.content
                else:
                    headers = {"User-Agent": self.user_agent}
                    try:
                        resp = self.http_client.get(self.target_url, headers=headers, timeout=self.timeout_seconds)
                        if resp.status_code != 200:
                            self.execution_status = "LISTING_REQUEST_FAILED"
                            self.execution_remarks = f"LISTING_REQUEST_FAILED: HTTP {resp.status_code} while accessing monitoring endpoint {self.target_url}"
                            self.logger.warning(self.execution_remarks)
                            return b""
                        raw_html = resp.content
                    except Exception as exc:
                        self.execution_status = "LISTING_REQUEST_FAILED"
                        self.execution_remarks = f"LISTING_REQUEST_FAILED: Network error while accessing monitoring endpoint: {exc}"
                        self.logger.warning(self.execution_remarks)
                        return b""
            else:
                headers = {"User-Agent": self.user_agent}
                try:
                    resp = self.http_client.get(self.target_url, headers=headers, timeout=self.timeout_seconds)
                    if resp.status_code != 200:
                        self.execution_status = "LISTING_REQUEST_FAILED"
                        self.execution_remarks = f"LISTING_REQUEST_FAILED: HTTP {resp.status_code} while accessing monitoring endpoint {self.target_url}"
                        self.logger.warning(self.execution_remarks)
                        return b""
                    raw_html = resp.content
                except Exception as exc:
                    self.execution_status = "LISTING_REQUEST_FAILED"
                    self.execution_remarks = f"LISTING_REQUEST_FAILED: Network error while accessing monitoring endpoint: {exc}"
                    self.logger.warning(self.execution_remarks)
                    return b""

        soup = BeautifulSoup(raw_html, "html.parser")

        from scrapers.html_strategies import is_javascript_shell
        from scrapers.adapters import get_discovery_adapter

        adapter = get_discovery_adapter(self.source, self.hbs_table, target_url=self.target_url, http_client=self.http_client)
        if adapter and (is_javascript_shell(soup) or not soup.find_all("table")):
            res = adapter.discover()
            self._adapter_diagnostics = res.diagnostics.to_dict()
            if res.success and res.selected_candidate and res.document_url:
                c_bytes, s_hash, a_type, d_err = self._download_document_artifact(res.document_url)
                if c_bytes:
                    self.downloaded_artifact_bytes = c_bytes
                    self.downloaded_artifact_hash = s_hash
                    self.downloaded_artifact_type = a_type
                    self.execution_status = "SUCCESS"
                    self.execution_remarks = res.remarks
                    sel = res.selected_candidate
                    entry = PublicationEntry(
                        period=NormalizedPeriod(
                            year=sel.get("end_year") or sel.get("year") or 2024,
                            month=None,
                            normalized=sel.get("period") or str(sel.get("year") or 2024),
                            raw_label=sel.get("title") or sel.get("period") or "Publication",
                            sort_key=(sel.get("end_year") or sel.get("year") or 2024, 0),
                        ),
                        document_url=res.document_url,
                        uploaded_date_raw=sel.get("date_str"),
                        uploaded_date_iso=sel.get("date_str"),
                        uploaded_date_dt=sel.get("date"),
                        row_text=sel.get("title", ""),
                    )
                    self.selected_entry = entry
                    self.discovered_entries = [entry]
                    return c_bytes
                else:
                    self.execution_status = "DOWNLOAD_FAILED"
                    self.execution_remarks = d_err
                    return b""
            elif res.status in ("BROWSER_REQUIRED", "DYNAMIC_PAGE_UNRESOLVED"):
                self.execution_status = res.status
                self.execution_remarks = res.remarks
                return b""
            elif res.status == "SECTION_NOT_FOUND":
                self.execution_status = "SECTION_NOT_FOUND"
                self.execution_remarks = res.remarks
                return b""
            elif res.status in ("TARGET_NOT_FOUND", "EMPTY_RESULTS"):
                self.execution_status = "NO_VALID_PUBLICATIONS"
                self.execution_remarks = res.remarks
                return b""

        # 1. Dynamically discover section dropdown options
        self.discovered_sections = discover_sections(soup, base_url=self.target_url)
        self.discovered_sections_count = len(self.discovered_sections)

        # 2. Identify configured section
        configured_section = (
            self.config.get("category")
            or self.config.get("publication_section")
            or getattr(self.hbs_table, "publication_section", None)
        )

        matched_option: Optional[SectionOption] = None
        if configured_section:
            norm_cfg = normalize_section_label(configured_section)
            for opt in self.discovered_sections:
                if normalize_section_label(opt.name) == norm_cfg:
                    matched_option = opt
                    break

            if not matched_option and self.discovered_sections:
                # Requirement 4: specific SECTION_NOT_FOUND failure, do NOT perform fuzzy matching
                self.execution_status = "SECTION_NOT_FOUND"
                discovered_names = [o.name for o in self.discovered_sections]
                self.execution_remarks = (
                    f"SECTION_NOT_FOUND: Configured publication section '{configured_section}' "
                    f"was not found in live dropdown options ({len(discovered_names)} discovered: {', '.join(discovered_names[:6])})."
                )
                self.logger.warning(self.execution_remarks)
                return b""

            self.matched_section = matched_option
            if matched_option:
                self.logger.info("Found matching dropdown section: '%s' (value=%s)", matched_option.name, matched_option.value)

        # 3. Discover publication entries
        # First check if the initial page already contains the section's publication data
        entries = self._extract_entries_from_soup(soup, base_url=self.target_url)

        # If not present in initial HTML and a section option was matched, replay deterministic request
        if not entries and matched_option:
            self.logger.info("Replaying deterministic request for section '%s'...", matched_option.name)
            entries = self._fetch_section_entries(matched_option, soup)

        # Handle pagination if discovered and valid
        if entries:
            pagination_urls = self._discover_pagination_urls(soup, current_url=self.target_url)
            if pagination_urls and len(entries) > 0:
                is_newest_first = len(entries) >= 2 and entries[0].period >= entries[-1].period
                if not is_newest_first:
                    for next_url in pagination_urls[:2]:
                        try:
                            p_resp = self.http_client.get(next_url, headers=headers, timeout=self.timeout_seconds)
                            if p_resp.status_code == 200:
                                p_soup = BeautifulSoup(p_resp.content, "html.parser")
                                p_entries = self._extract_entries_from_soup(p_soup, base_url=next_url)
                                entries.extend(p_entries)
                        except Exception as p_err:
                            self.logger.debug("Pagination fetch error for %s: %s", next_url, p_err)

        self.discovered_entries = entries

        if not entries:
            err_msg = f"NO_VALID_PUBLICATIONS: No valid publication period entries discovered on {self.target_url}"
            self.execution_status = "NO_VALID_PUBLICATIONS"
            self.execution_remarks = err_msg
            self.logger.warning(err_msg)
            return b""

        # 4. Determine Latest Publication Period Dynamically (Requirement 8)
        # NEVER assume first row = latest. Sort chronologically using NormalizedPeriod.sort_key!
        entries.sort(key=lambda e: e.period.sort_key, reverse=True)

        pub_target = (
            self.config.get("publication_target")
            or getattr(self.hbs_table, "publication_target", "LATEST_AVAILABLE")
            or "LATEST_AVAILABLE"
        )
        if pub_target.upper() == "LATEST_AVAILABLE":
            self.selected_entry = entries[0]
        else:
            norm_target = PeriodParser.parse(pub_target)
            target_match = None
            if norm_target:
                target_match = next((e for e in entries if e.period == norm_target), None)
            if not target_match:
                target_match = next((e for e in entries if pub_target.lower() in e.period.raw_label.lower()), None)
            self.selected_entry = target_match or entries[0]

        latest = self.selected_entry

        self.logger.info(
            "Selected Chronologically Latest Publication: %s (%s) | Uploaded: %s | Document URL: %s",
            latest.period.raw_label,
            latest.period.normalized,
            latest.uploaded_date_raw or "N/A",
            latest.document_url or "NONE",
        )

        # 5. Actual Document Download & Validation (Requirement 9 & 10)
        if not latest.document_url:
            self.execution_status = "PUBLICATION_NOT_FOUND"
            self.execution_remarks = (
                f"PUBLICATION_NOT_FOUND: Discovered publication '{latest.period.raw_label}' "
                f"({latest.period.normalized}), but no document download link is available."
            )
            self.logger.warning(self.execution_remarks)
            return b""

        art_bytes, art_hash, art_type, art_err = self._download_document_artifact(latest.document_url)
        if art_err or not art_bytes:
            if art_err and ("HTML" in art_err or "Expected PDF" in art_err or "empty" in art_err.lower()):
                self.execution_status = "INVALID_ARTIFACT"
                self.execution_remarks = f"INVALID_ARTIFACT: {art_err}"
            else:
                self.execution_status = "DOCUMENT_DOWNLOAD_FAILED"
                self.execution_remarks = f"DOCUMENT_DOWNLOAD_FAILED: Failed to download artifact for '{latest.period.raw_label}': {art_err}"
            self.logger.warning(self.execution_remarks)
            return b""

        self.downloaded_artifact_bytes = art_bytes
        self.downloaded_artifact_hash = art_hash
        self.downloaded_artifact_type = art_type
        self.execution_status = "SUCCESS"
        self.execution_remarks = (
            f"Successfully acquired publication '{latest.period.raw_label}' "
            f"({latest.period.normalized}) [SHA-256: {art_hash[:16]}...]"
        )

        latest.artifact_bytes = art_bytes
        latest.artifact_hash = art_hash
        latest.artifact_type = art_type

        return art_bytes

    def extract_metadata(self, content: bytes) -> PublicationMetadata:
        """Construct normalized PublicationMetadata from the latest selected publication entry."""
        latest = self.selected_entry
        tbl_num = getattr(self.hbs_table, "table_number", None)
        entity_name = (
            f"Table {tbl_num}: {getattr(self.hbs_table, 'table_name', self.source.source_name)}"
            if tbl_num
            else self.source.source_name
        )
        configured_section = (
            getattr(self.hbs_table, "publication_section", None)
            or self.config.get("category")
            or self.config.get("publication_section")
        )
        section_found_val = (
            False
            if self.execution_status == "SECTION_NOT_FOUND"
            else (True if (self.matched_section or not configured_section) else None)
        )

        if not latest:
            err_meta = PublicationMetadata(
                source_name=entity_name,
                publication_title=None,
                publication_period=None,
                publication_url=self.target_url,
                document_url=None,
                file_hash=None,
                status=self.execution_status,
                remarks=self.execution_remarks or "No publication entries discovered",
                target_type="PUBLICATION_LISTING",
                is_dry_run=self.dry_run,
                publication_section=configured_section,
                section_found=section_found_val,
                candidates_found=len(self.discovered_entries),
                raw_metadata={
                    "discovered_sections_count": len(self.discovered_sections),
                    "records_found": len(self.discovered_entries),
                },
            )
            if getattr(self, "_adapter_diagnostics", None):
                err_meta.diagnostics = self._adapter_diagnostics
                err_meta.requests_attempted = self._adapter_diagnostics.get("requests_attempted")
                err_meta.pages_examined = self._adapter_diagnostics.get("pages_examined")
                err_meta.candidates_found = self._adapter_diagnostics.get("candidates_found")
                err_meta.selected_candidate = self._adapter_diagnostics.get("selected_candidate")
                err_meta.resolved_document_url = self._adapter_diagnostics.get("resolved_document_url")
                err_meta.failure_reason = self._adapter_diagnostics.get("failure_reason")
            return err_meta

        doc_url = latest.document_url
        file_name = doc_url.split("/")[-1].split("?")[0] if (doc_url and "/" in doc_url) else None

        meta = PublicationMetadata(
            source_name=entity_name,
            publication_title=latest.period.raw_label,
            publication_period=latest.period.normalized,
            publication_year=latest.period.year,
            publication_url=doc_url or self.target_url,
            document_url=doc_url,
            file_name=file_name,
            file_hash=self.downloaded_artifact_hash,
            artifact_type=self.downloaded_artifact_type or "PDF",
            document_type=self.downloaded_artifact_type or "PDF",
            file_size=len(self.downloaded_artifact_bytes) if self.downloaded_artifact_bytes else 0,
            uploaded_date=latest.uploaded_date_iso or latest.uploaded_date_raw,
            publication_identity=latest.period.normalized,
            publication_label=latest.period.raw_label,
            publication_section=configured_section,
            publication_target=self.config.get("publication_target") or getattr(self.hbs_table, "publication_target", "LATEST_AVAILABLE"),
            section_found=section_found_val,
            target_type="PUBLICATION_LISTING",
            is_dry_run=self.dry_run,
            status=self.execution_status,
            remarks=self.execution_remarks,
            candidates_found=len(self.discovered_entries),
            raw_metadata={
                "discovered_sections_count": len(self.discovered_sections),
                "records_found": len(self.discovered_entries),
            },
        )
        if getattr(self, "_adapter_diagnostics", None):
            meta.diagnostics = self._adapter_diagnostics
            meta.requests_attempted = self._adapter_diagnostics.get("requests_attempted")
            meta.pages_examined = self._adapter_diagnostics.get("pages_examined")
            meta.candidates_found = self._adapter_diagnostics.get("candidates_found")
            meta.selected_candidate = self._adapter_diagnostics.get("selected_candidate")
            meta.resolved_document_url = self._adapter_diagnostics.get("resolved_document_url")
            meta.failure_reason = self._adapter_diagnostics.get("failure_reason")
            if not meta.publication_title and self._adapter_diagnostics.get("selected_candidate"):
                meta.publication_title = self._adapter_diagnostics["selected_candidate"].get("title")

        return meta

    def scrape(self, dry_run: bool = False) -> PublicationMetadata:
        """Execute full discovery, period resolution, and artifact extraction pipeline."""
        if dry_run:
            self.dry_run = True
        raw = self.fetch(dry_run=self.dry_run)
        return self.extract_metadata(raw)

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate whether acquired metadata represents a valid publication."""
        if not metadata:
            return False
        if metadata.status in (
            "LANGUAGE_SWITCH_FAILED",
            "SECTION_NOT_FOUND",
            "INVALID_ARTIFACT",
            "DOCUMENT_DOWNLOAD_FAILED",
            "PUBLICATION_NOT_FOUND",
            "NO_VALID_PUBLICATIONS",
            "LISTING_REQUEST_FAILED",
        ):
            return False
        if metadata.remarks and (
            "LANGUAGE_SWITCH_FAILED" in metadata.remarks
            or "NOT_FOUND" in metadata.remarks
            or "FAILED" in metadata.remarks
            or "INVALID_ARTIFACT" in metadata.remarks
        ):
            return False
        return bool(metadata.file_hash and (metadata.publication_period or metadata.publication_identity))


__all__ = [
    "NormalizedPeriod",
    "PeriodParser",
    "PublicationEntry",
    "PublicationListingScraper",
    "SectionOption",
    "UploadedDateParser",
    "discover_sections",
    "is_placeholder_section",
    "normalize_section_label",
    "validate_document_artifact",
]
