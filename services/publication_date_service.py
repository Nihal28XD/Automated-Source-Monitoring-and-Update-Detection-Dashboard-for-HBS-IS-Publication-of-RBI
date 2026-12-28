"""Publication reporting period and upload/update date tracking service.

Extracts:
1. Actual reporting period represented by the publication (e.g. '2024-25', 'FY 2025', 'January 2026').
2. Source upload / last updated date with provenance category, confidence score, and evidence string.
3. Distinguishes source upload dates from system detection dates.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# Common regex patterns for financial years, quarters, and months
RE_FY_DASH = re.compile(r"\b(20\d\d)[-–—/](\d{2,4})\b", re.IGNORECASE)
RE_FY_PREFIX = re.compile(r"\b(?:FY|F\.Y\.)\s*(20\d\d|\d{2})(?:[-–—/](\d{2,4}))?\b", re.IGNORECASE)
RE_QUARTER_FY = re.compile(r"\b(Q[1-4]|Quarter\s+[1-4])\s*(?:of\s+)?(?:FY\s*)?(20\d\d(?:[-–—/]\d{2,4})?|\d{2}[-–—/]\d{2})\b", re.IGNORECASE)
RE_MONTH_YEAR = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[-,\s]+(20\d\d)\b",
    re.IGNORECASE,
)
RE_STANDALONE_YEAR = re.compile(r"\b(20[1-3]\d)\b")


@dataclass
class PublicationDateResult:
    """Provenance and extracted dates for a publication artifact."""

    published_at: Optional[datetime] = None
    last_updated_at: Optional[datetime] = None
    date_type: str = "UNAVAILABLE"
    confidence: float = 0.0
    evidence: str = "Upload date unavailable"

    @property
    def display_date(self) -> str:
        """Formatted representation for UI display."""
        target = self.last_updated_at or self.published_at
        if target:
            return target.strftime("%d %b %Y, %H:%M UTC")
        return "Upload date unavailable"


class PublicationDateService:
    """Service to discover and extract source dates and reporting periods."""

    @classmethod
    def parse_http_date(cls, date_str: Optional[str]) -> Optional[datetime]:
        """Parse HTTP date header string (RFC 7231 / RFC 2822)."""
        if not date_str or not isinstance(date_str, str):
            return None
        s = date_str.strip()
        if not s:
            return None
        try:
            dt = parsedate_to_datetime(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @classmethod
    def parse_datetime_str(cls, val: Any) -> Optional[datetime]:
        """Safely parse various datetime formats into UTC datetime."""
        if val is None:
            return None
        if isinstance(val, datetime):
            if val.tzinfo is None:
                return val.replace(tzinfo=timezone.utc)
            return val.astimezone(timezone.utc)
        if isinstance(val, date):
            return datetime(val.year, val.month, val.day, tzinfo=timezone.utc)
        if not isinstance(val, str):
            return None

        val = val.strip()
        if not val or val.lower() in ("null", "none", "n/a", "unavailable"):
            return None

        # 1. Try ISO-8601
        try:
            # Replace trailing Z with UTC
            iso_str = val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass

        # 2. Try HTTP format
        dt = cls.parse_http_date(val)
        if dt:
            return dt

        # 3. Try standard Indian / common date formats
        for fmt in (
            "%d/%m/%Y",
            "%d-%m-%Y",
            "%Y-%m-%d",
            "%d/%m/%Y %H:%M:%S",
            "%d-%m-%Y %H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%d %b %Y",
            "%d %B %Y",
            "%b %d, %Y",
            "%B %d, %Y",
        ):
            try:
                parsed = datetime.strptime(val, fmt)
                return parsed.replace(tzinfo=timezone.utc)
            except Exception:
                continue

        return None

    @classmethod
    def extract_dates_from_excel(cls, file_bytes: bytes) -> Optional[Tuple[Optional[datetime], Optional[datetime]]]:
        """Extract created and modified timestamps from Excel openpyxl core properties."""
        if not file_bytes:
            return None
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True)
            props = wb.properties
            created = cls.parse_datetime_str(props.created) if props and props.created else None
            modified = cls.parse_datetime_str(props.modified) if props and props.modified else None
            wb.close()
            return created, modified
        except Exception as exc:
            logger.debug("Could not extract Excel metadata timestamps: %s", exc)
            return None

    @classmethod
    def extract_dates_from_pdf(cls, file_bytes: bytes) -> Optional[Tuple[Optional[datetime], Optional[datetime]]]:
        """Extract CreationDate and ModDate from PDF internal metadata."""
        if not file_bytes:
            return None
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(file_bytes))
            metadata = reader.metadata
            if not metadata:
                return None

            def parse_pdf_date(raw: Optional[str]) -> Optional[datetime]:
                if not raw or not isinstance(raw, str):
                    return None
                # PDF date format: D:YYYYMMDDHHmmSSOHH'mm'
                clean = re.sub(r"[D:]", "", raw).strip()
                match = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", clean)
                if match:
                    parts = [int(p) if p else 0 for p in match.groups()]
                    try:
                        return datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], tzinfo=timezone.utc)
                    except Exception:
                        pass
                return None

            c_date = parse_pdf_date(getattr(metadata, "creation_date", None) or metadata.get("/CreationDate"))
            m_date = parse_pdf_date(getattr(metadata, "modification_date", None) or metadata.get("/ModDate"))
            return c_date, m_date
        except Exception as exc:
            logger.debug("Could not extract PDF metadata timestamps: %s", exc)
            return None

    @classmethod
    def extract_publication_dates(
        cls,
        http_headers: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        file_bytes: Optional[bytes] = None,
        file_type: Optional[str] = None,
        html_soup: Optional[Any] = None,
        candidate_meta: Optional[Dict[str, Any]] = None,
    ) -> PublicationDateResult:
        """Extract publication upload/update date with strict priority hierarchy."""
        # 1. Official API JSON Metadata (Confidence: 0.95)
        if json_data and isinstance(json_data, dict):
            for pub_key in ("published_at", "publish_date", "release_date", "upload_date", "created_at", "publication_date"):
                if pub_key in json_data and json_data[pub_key]:
                    dt = cls.parse_datetime_str(json_data[pub_key])
                    if dt:
                        up_dt = cls.parse_datetime_str(json_data.get("updated_at") or json_data.get("last_modified"))
                        return PublicationDateResult(
                            published_at=dt,
                            last_updated_at=up_dt or dt,
                            date_type="API_TIMESTAMP",
                            confidence=0.95,
                            evidence=f"API JSON field '{pub_key}': {json_data[pub_key]}",
                        )

        # 2. Candidate metadata passed from adapter/discovery (e.g. MOSPI listing dates)
        if candidate_meta and isinstance(candidate_meta, dict):
            for k in ("upload_date", "uploaded_date", "release_date", "publication_date"):
                val = candidate_meta.get(k)
                if val:
                    dt = cls.parse_datetime_str(val)
                    if dt:
                        return PublicationDateResult(
                            published_at=dt,
                            last_updated_at=dt,
                            date_type="PORTAL_METADATA",
                            confidence=0.90,
                            evidence=f"Portal metadata '{k}': {val}",
                        )

        # 3. HTTP Headers (Last-Modified, Date) (Confidence: 0.88)
        if http_headers and isinstance(http_headers, dict):
            last_mod = http_headers.get("Last-Modified") or http_headers.get("last-modified")
            if last_mod:
                dt = cls.parse_http_date(last_mod)
                if dt:
                    return PublicationDateResult(
                        published_at=dt,
                        last_updated_at=dt,
                        date_type="HTTP_LAST_MODIFIED",
                        confidence=0.88,
                        evidence=f"HTTP Last-Modified: {last_mod}",
                    )

        # 4. Document Internal Metadata (OpenPyXL / PDF) (Confidence: 0.82)
        if file_bytes:
            fmt_upper = (file_type or "").upper()
            if "XLS" in fmt_upper or "SHEET" in fmt_upper or file_bytes[:4] == b"PK\x03\x04":
                res = cls.extract_dates_from_excel(file_bytes)
                if res and (res[0] or res[1]):
                    c_dt, m_dt = res
                    chosen = m_dt or c_dt
                    return PublicationDateResult(
                        published_at=c_dt or chosen,
                        last_updated_at=chosen,
                        date_type="EXCEL_CORE_PROPERTIES",
                        confidence=0.82,
                        evidence=f"Excel core.xml properties modified={chosen.isoformat() if chosen else 'None'}",
                    )
            elif "PDF" in fmt_upper or file_bytes[:5] == b"%PDF-":
                res = cls.extract_dates_from_pdf(file_bytes)
                if res and (res[0] or res[1]):
                    c_dt, m_dt = res
                    chosen = m_dt or c_dt
                    return PublicationDateResult(
                        published_at=c_dt or chosen,
                        last_updated_at=chosen,
                        date_type="PDF_METADATA",
                        confidence=0.82,
                        evidence=f"PDF document catalog info modified={chosen.isoformat() if chosen else 'None'}",
                    )

        # 5. HTML Page DOM Meta Tags (Confidence: 0.75)
        if html_soup:
            try:
                for meta_name in (
                    "article:published_time",
                    "article:modified_time",
                    "publication_date",
                    "pubdate",
                    "date",
                    "dc.date",
                    "last-modified",
                ):
                    tag = html_soup.find("meta", attrs={"name": meta_name}) or html_soup.find(
                        "meta", attrs={"property": meta_name}
                    )
                    if tag and tag.get("content"):
                        content = tag["content"].strip()
                        dt = cls.parse_datetime_str(content)
                        if dt:
                            return PublicationDateResult(
                                published_at=dt,
                                last_updated_at=dt,
                                date_type="PAGE_DOM",
                                confidence=0.75,
                                evidence=f"HTML meta[{meta_name}]: {content}",
                            )
            except Exception:
                pass

        # 6. Fallback: Unavailable
        return PublicationDateResult(
            published_at=None,
            last_updated_at=None,
            date_type="UNAVAILABLE",
            confidence=0.0,
            evidence="Upload date unavailable",
        )

    @classmethod
    def extract_reporting_period_from_excel(cls, file_bytes: bytes) -> Optional[str]:
        """Scan Excel worksheet names, titles, header rows and footnotes to find reporting period."""
        if not file_bytes:
            return None
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)

            # 1. Check sheet names first (e.g. "2023-24", "GSVA_2023-24", "FY25")
            for sheet_name in wb.sheetnames:
                p = cls.extract_reporting_period_from_text(sheet_name)
                if p:
                    wb.close()
                    return p

            # 2. Check top header rows (rows 1-15) of the first 3 sheets
            for sheet_name in wb.sheetnames[:3]:
                ws = wb[sheet_name]
                row_count = 0
                for row in ws.iter_rows(values_only=True):
                    row_count += 1
                    if row_count > 15:
                        break
                    row_text = " ".join([str(c) for c in row if c is not None])
                    p = cls.extract_reporting_period_from_text(row_text)
                    if p:
                        wb.close()
                        return p

            wb.close()
        except Exception as exc:
            logger.debug("Error extracting reporting period from Excel workbook: %s", exc)

        return None

    @classmethod
    def extract_reporting_period_from_text(cls, text: Optional[str]) -> Optional[str]:
        """Extract canonical reporting period string from title, caption, header or filename."""
        if not text or not isinstance(text, str):
            return None
        # Replace underscores with spaces so delimiters like GSVA_2024-25 or report_Q1_2025 match word boundaries
        s = text.replace("_", " ").strip()
        if not s:
            return None

        # 1. Match Quarter + FY: e.g. "Q1 2024-25"
        m_q = RE_QUARTER_FY.search(s)
        if m_q:
            return f"{m_q.group(1).upper()} {m_q.group(2)}"

        # 2. Match Month + Year: e.g. "January 2026", "Jan 2026"
        m_m = RE_MONTH_YEAR.search(s)
        if m_m:
            return f"{m_m.group(1).capitalize()} {m_m.group(2)}"

        # 3. Match FY Prefix: e.g. "FY 2024-25" or "FY2025" or "FY 2025"
        m_fyp = RE_FY_PREFIX.search(s)
        if m_fyp:
            y1 = m_fyp.group(1)
            y2 = m_fyp.group(2)
            if y2:
                if len(y2) == 2 and len(y1) == 4:
                    return f"20{y1[-2:]}-{y2}" if not y1.startswith("20") else f"{y1}-{y2}"
                return f"{y1}-{y2}"
            return f"FY {y1}"

        # 4. Match Standard Financial Year: e.g. "2024-25" or "2023-2024"
        m_fy = RE_FY_DASH.search(s)
        if m_fy:
            start_y = int(m_fy.group(1))
            end_raw = m_fy.group(2)
            if len(end_raw) == 2:
                end_y = (start_y // 100) * 100 + int(end_raw)
            else:
                end_y = int(end_raw)
            if 0 <= (end_y - start_y) <= 2:
                return f"{start_y}-{str(end_y)[-2:]}"

        return None

    @classmethod
    def determine_reporting_period(
        cls,
        file_bytes: Optional[bytes] = None,
        file_type: Optional[str] = None,
        publication_title: Optional[str] = None,
        document_url: Optional[str] = None,
        portal_period: Optional[str] = None,
    ) -> Optional[str]:
        """Determine reporting period using the required priority order:
        1. Document contents and metadata.
        2. Excel worksheet names, headings, footnotes.
        3. Official publication metadata.
        4. Publication title and filename as supporting evidence.
        """
        # Priority 1 & 2: Excel / Document Contents
        if file_bytes and (
            not file_type
            or "EXCEL" in file_type.upper()
            or "XLS" in file_type.upper()
            or "SHEET" in file_type.upper()
            or file_bytes[:4] == b"PK\x03\x04"
            or file_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        ):
            excel_period = cls.extract_reporting_period_from_excel(file_bytes)
            if excel_period:
                return excel_period

        # Priority 3: Official publication metadata
        if portal_period and str(portal_period).strip():
            norm_portal = cls.extract_reporting_period_from_text(str(portal_period))
            if norm_portal:
                return norm_portal
            return str(portal_period).strip()

        # Priority 4: Title and filename
        if publication_title:
            title_period = cls.extract_reporting_period_from_text(publication_title)
            if title_period:
                return title_period

        if document_url:
            from urllib.parse import urlparse
            import os
            fname = os.path.basename(urlparse(document_url).path)
            fn_period = cls.extract_reporting_period_from_text(fname)
            if fn_period:
                return fn_period

        return None
