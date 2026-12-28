"""Centralized artifact validation and SHA-256 hashing service."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from scrapers.publication_listing_scraper import validate_document_artifact
from utils.helpers import is_valid_sha256
from utils.security import get_max_download_size_bytes

logger = logging.getLogger(__name__)


@dataclass
class ValidatedArtifact:
    """Result of validating downloaded publication bytes and generating SHA-256."""

    valid: bool
    artifact_type: str = "UNKNOWN"
    file_size: int = 0
    sha256: Optional[str] = None
    error: Optional[str] = None


@dataclass
class HashIntegrityVerificationResult:
    """Structured diagnostic result for pre-hash content validation and independent SHA-256 verification."""

    verification_status: str  # "VALIDATED" | "REJECTED" | "NEEDS_REVIEW" | "FAILED"
    valid: bool
    needs_review: bool = False
    sha256: Optional[str] = None
    independent_sha256: Optional[str] = None
    canonical_content_hash: Optional[str] = None
    hashes_match: bool = False
    file_size: int = 0
    detected_format: str = "UNKNOWN"
    content_type: str = ""
    content_validation_result: str = ""
    title_matching_result: str = "NOT_APPLICABLE"
    reporting_period_result: str = "NOT_APPLICABLE"
    publication_title: Optional[str] = None
    source_url: Optional[str] = None
    acquisition_method: Optional[str] = None
    acquired_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    error: Optional[str] = None
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verification_status": self.verification_status,
            "valid": self.valid,
            "needs_review": self.needs_review,
            "sha256": self.sha256,
            "independent_sha256": self.independent_sha256,
            "canonical_content_hash": self.canonical_content_hash,
            "hashes_match": self.hashes_match,
            "file_size": self.file_size,
            "detected_format": self.detected_format,
            "content_type": self.content_type,
            "content_validation_result": self.content_validation_result,
            "title_matching_result": self.title_matching_result,
            "reporting_period_result": self.reporting_period_result,
            "publication_title": self.publication_title,
            "source_url": self.source_url,
            "acquisition_method": self.acquisition_method,
            "acquired_at": self.acquired_at,
            "error": self.error,
            "evidence": self.evidence,
        }


@dataclass
class DatasetInspectionResult:
    """Result of inspecting tabular (XLSX/CSV) dataset completeness and reporting periods."""

    is_complete: bool
    total_data_rows: int = 0
    sheets: List[str] = field(default_factory=list)
    period_columns: List[str] = field(default_factory=list)
    distinct_periods_count: int = 0
    min_period: Optional[str] = None
    max_period: Optional[str] = None
    latest_year: Optional[int] = None
    latest_month: Optional[int] = None
    error: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)


_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def parse_period_token(val: Any) -> Optional[Tuple[int, int, str]]:
    """Parse a cell or string into (year, month_or_0, normalized_label) for sorting."""
    if val is None:
        return None
    if isinstance(val, (datetime, date)):
        return (val.year, val.month, val.strftime("%b-%Y").upper())

    s = " ".join(str(val).strip().split())
    if not s or len(s) > 60:
        return None
    # Ignore base-year notes such as "Base : 2010=100"
    if "base" in s.lower() and "=" in s:
        return None

    # DD-MMM-YYYY or DD/MMM/YYYY (e.g. 31-Oct-2026)
    m = re.match(r"^(?:\d{1,2}[-/\s])?([A-Za-z]{3,9})[-/\s](\d{4})$", s)
    if m:
        mon = _MONTH_MAP.get(m.group(1).lower())
        yr = int(m.group(2))
        if mon and 1950 <= yr <= 2100:
            return (yr, mon, f"{m.group(1)[:3].upper()}-{yr}")

    # YYYY-MM or YYYY/MM or YYYY-MM-DD
    m = re.match(r"^(\d{4})[-/](\d{1,2})(?:[-/]\d{1,2})?$", s)
    if m:
        yr, mon = int(m.group(1)), int(m.group(2))
        if 1950 <= yr <= 2100 and 1 <= mon <= 12:
            return (yr, mon, s)

    # Quarter Q1 2026 / Q4 FY2025-26
    m = re.match(r"^Q([1-4])\s*[-/]?\s*(\d{4})$", s, re.IGNORECASE)
    if m:
        q, yr = int(m.group(1)), int(m.group(2))
        if 1950 <= yr <= 2100:
            return (yr, q * 3, f"Q{q}-{yr}")

    # Fiscal year 2025-26 or 2025-2026
    m = re.match(r"^(\d{4})\s*[-/]\s*(\d{2,4})$", s)
    if m:
        sy = int(m.group(1))
        ey_raw = m.group(2)
        ey = int(ey_raw) if len(ey_raw) == 4 else int(str(sy)[:2] + ey_raw)
        if 1950 <= sy <= 2100 and sy <= ey <= sy + 1:
            return (ey, 3, f"{sy}-{str(ey)[-2:]}")

    # Standalone 4-digit year
    m = re.match(r"^(\d{4})$", s)
    if m:
        yr = int(m.group(1))
        if 1950 <= yr <= 2100:
            return (yr, 0, str(yr))

    return None


class ArtifactValidationService:
    """Single shared service for document signature validation and SHA-256 hashing."""

    @staticmethod
    def compute_pdf_canonical_hash(raw_bytes: bytes) -> Optional[str]:
        """Compute deterministic SHA-256 from logical PDF text in reading order, excluding metadata/timestamps."""
        import json
        import unicodedata

        pages_text: List[str] = []
        try:
            import fitz  # PyMuPDF

            doc = fitz.open(stream=raw_bytes, filetype="pdf")
            try:
                for page in doc:
                    txt = page.get_text("text", sort=True) or ""
                    pages_text.append(txt)
            finally:
                doc.close()
        except Exception:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw_bytes))
            for page in reader.pages:
                pages_text.append(page.extract_text() or "")

        normalized_pages: List[List[str]] = []
        total_chars = 0
        for p_txt in pages_text:
            norm = unicodedata.normalize("NFKC", p_txt).replace("\r\n", "\n").replace("\r", "\n")
            lines = []
            for ln in norm.split("\n"):
                collapsed = re.sub(r"[ \t\f\v]+", " ", ln).strip()
                if collapsed:
                    lines.append(collapsed)
                    total_chars += len(collapsed)
            normalized_pages.append(lines)

        if not normalized_pages or total_chars == 0:
            return None

        payload = json.dumps({"format": "PDF", "pages": normalized_pages}, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def compute_csv_canonical_hash(raw_bytes: bytes) -> str:
        """Compute deterministic SHA-256 from normalized CSV rows, headers, and cell values."""
        import json
        import unicodedata

        text: Optional[str] = None
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = raw_bytes.decode("utf-8", errors="replace")

        text = text.replace("\r\n", "\n").replace("\r", "\n")
        sample = text[:4096]
        dialect = None
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        except Exception:
            dialect = None

        reader = csv.reader(io.StringIO(text), dialect=dialect) if dialect else csv.reader(io.StringIO(text))
        normalized_rows: List[List[str]] = []
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            normalized_rows.append([unicodedata.normalize("NFKC", cell).strip() for cell in row])

        if not normalized_rows:
            raise ValueError("CSV contains no meaningful rows.")

        payload = json.dumps({"format": "CSV", "rows": normalized_rows}, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def validate_and_hash_bytes(
        cls,
        raw_bytes: Optional[bytes],
        *,
        mime_type: Optional[str] = None,
        filename: Optional[str] = None,
        max_bytes: Optional[int] = None,
    ) -> ValidatedArtifact:
        """Validate actual document bytes, reject HTML/empty/error payloads, and compute SHA-256."""
        limit_bytes = max_bytes if max_bytes is not None else get_max_download_size_bytes()
        if not raw_bytes:
            return ValidatedArtifact(valid=False, error="Empty document payload (0 bytes).")

        file_size = len(raw_bytes)
        if file_size > limit_bytes:
            return ValidatedArtifact(
                valid=False,
                file_size=file_size,
                error=f"Document size ({file_size} bytes) exceeds maximum allowed ({limit_bytes} bytes).",
            )

        is_valid, art_type, err_msg = validate_document_artifact(
            raw_bytes,
            mime_type=mime_type or "",
            filename=filename or "",
        )
        if not is_valid:
            return ValidatedArtifact(
                valid=False,
                artifact_type=art_type or "UNKNOWN",
                file_size=file_size,
                error=err_msg or "Artifact failed document signature/format validation.",
            )

        sha = hashlib.sha256(raw_bytes).hexdigest()
        if not is_valid_sha256(sha):
            return ValidatedArtifact(
                valid=False,
                artifact_type=art_type or "UNKNOWN",
                file_size=file_size,
                error="Generated checksum is not a valid 64-character SHA-256 hex digest.",
            )

        return ValidatedArtifact(
            valid=True,
            artifact_type=art_type or "UNKNOWN",
            file_size=file_size,
            sha256=sha,
        )

    @classmethod
    def classify_artifact_kind(
        cls,
        raw_bytes: Optional[bytes],
        *,
        mime_type: Optional[str] = None,
        filename: Optional[str] = None,
        http_status: Optional[int] = None,
    ) -> str:
        """Classify acquired bytes into a canonical artifact category.

        Categories:
          EMPTY | ACCESS_ERROR_PAGE | PDF | XLSX | XLS | DOCX | DOC | ZIP | CSV |
          JSON_API_RESPONSE | XML_METADATA | HTML_PUBLICATION_WRAPPER | HTML_LANDING_PAGE |
          INVALID_ARTIFACT
        """
        if not raw_bytes:
            return "EMPTY"
        if http_status in (401, 403):
            return "ACCESS_ERROR_PAGE"
        stripped = raw_bytes.lstrip()
        mime_l = (mime_type or "").split(";")[0].strip().lower()
        fn_l = (filename or "").lower()

        if stripped.startswith(b"%PDF-"):
            return "PDF"
        if stripped.startswith(b"PK\x03\x04"):
            if fn_l.endswith(".docx") or "wordprocessingml" in mime_l or b"word/" in stripped[:2000]:
                return "DOCX"
            if fn_l.endswith(".xlsx") or "spreadsheetml" in mime_l or "excel" in mime_l or b"xl/" in stripped[:2000]:
                return "XLSX"
            return "ZIP"
        if stripped.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            if fn_l.endswith(".doc") or "msword" in mime_l:
                return "DOC"
            return "XLS"

        head_l = stripped[:1024].lower()
        if head_l.startswith((b"<!doctype html", b"<html", b"<head", b"<body")) or "text/html" in mime_l:
            text_probe = raw_bytes[:8000].decode("utf-8", errors="ignore").lower()
            if any(
                p in text_probe
                for p in (
                    "access denied",
                    "403 forbidden",
                    "unauthorized",
                    "verify you are human",
                    "cf-turnstile",
                    "login required",
                    "404 not found",
                    "page not found",
                )
            ):
                return "ACCESS_ERROR_PAGE"
            if any(ext in text_probe for ext in (".pdf", ".xlsx", ".xls", ".csv")) or "iframe" in text_probe or "embed" in text_probe:
                return "HTML_PUBLICATION_WRAPPER"
            return "HTML_LANDING_PAGE"

        if "json" in mime_l or stripped.startswith((b"{", b"[")):
            return "JSON_API_RESPONSE"
        if "xml" in mime_l or stripped.startswith((b"<?xml", b"<rss", b"<feed", b"<soap", b"<xml")):
            return "XML_METADATA"

        ok, art_t, _ = validate_document_artifact(raw_bytes, mime_type=mime_type, filename=filename)
        if ok and art_t == "CSV":
            return "CSV"
        if ok and art_t:
            return art_t
        return "INVALID_ARTIFACT"

    @classmethod
    def match_document_content_to_target(
        cls,
        raw_bytes: Optional[bytes],
        artifact_type: Optional[str],
        *,
        expected_publication: Optional[str] = None,
        target_table: Optional[str] = None,
        source_url: str = "",
        max_pdf_pages: int = 250,
    ) -> Dict[str, Any]:
        """Inspect actual PDF/Excel content for publication identity and optional table target.

        Implements a two-level validation model:
          1. Publication validation: does the document belong to the expected publication family?
          2. Target-content validation: does the document contain the expected table/section?

        Handles opaque/hash filenames, broader document titles containing specific tables,
        common statistical synonyms (e.g. teledensity / tele-density / telephones per 100),
        and reports `text_extractable: False` clearly for image-only/scanned PDFs.
        """
        from scrapers.discovery import PublicationFamilyMatcher, is_latest_target, parse_period_and_years

        result: Dict[str, Any] = {
            "publication_matched": False,
            "target_matched": False if target_table else True,
            "detected_title": None,
            "detected_period": None,
            "detected_year": None,
            "publication_pages": [],
            "target_pages": [],
            "text_extractable": True,
            "pdf_page_count": 0,
            "matched_target_signals": [],
            "reason": "",
        }
        if not raw_bytes or not expected_publication or is_latest_target(expected_publication):
            result["reason"] = "No publication content check requested."
            return result

        art_u = (artifact_type or "").upper().strip()
        if not art_u or art_u == "UNKNOWN":
            if raw_bytes.lstrip().startswith(b"%PDF-"):
                art_u = "PDF"
            elif raw_bytes.lstrip().startswith(b"PK\x03\x04"):
                art_u = "XLSX"

        def _tokenize_target(text: str) -> List[str]:
            stop = {"of", "the", "and", "in", "for", "to", "by", "on", "at", "with", "from", "all", "table", "wise", "per"}
            raw_t = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split()
            return [w for w in raw_t if len(w) >= 3 and not w.isdigit() and w not in stop]

        # Domain-neutral statistical phrase synonyms for table-level content search
        _target_low = (target_table or "").lower()
        target_synonym_phrases: List[str] = []
        if any(k in _target_low for k in ("telephones per 100", "telephone density", "teledensity", "tele-density")):
            target_synonym_phrases.extend([
                "telephones per 100",
                "telephone density",
                "tele-density",
                "teledensity",
                "per 100 population",
                "per 100 inhabitants",
            ])
        if "wool production" in _target_low:
            target_synonym_phrases.extend([
                "wool production",
                "estimates of wool",
                "production of wool",
            ])

        pub_norm = " ".join(re.sub(r"[^a-z0-9]+", " ", expected_publication.lower()).split())
        pub_tokens = _tokenize_target(expected_publication)
        tgt_tokens = _tokenize_target(target_table or "")

        meta_title = ""
        page_texts: List[str] = []
        if art_u == "PDF":
            try:
                import fitz

                doc = fitz.open(stream=raw_bytes, filetype="pdf")
                try:
                    result["pdf_page_count"] = len(doc)
                    meta_title = str((doc.metadata or {}).get("title") or "").strip()
                    limit = min(len(doc), max(1, max_pdf_pages))
                    for i in range(limit):
                        page_texts.append(doc[i].get_text() or "")
                finally:
                    doc.close()
                total_chars = sum(len(t.strip()) for t in page_texts)
                if total_chars < 20:
                    result["text_extractable"] = False
            except Exception as exc:
                result["reason"] = f"PDF text extraction unavailable: {exc}"
                return result
        elif art_u in ("XLSX", "XLS"):
            try:
                if art_u == "XLSX":
                    import openpyxl

                    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
                    try:
                        for sn in wb.sheetnames[:10]:
                            ws = wb[sn]
                            lines = [sn]
                            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                                if r_idx >= 40:
                                    break
                                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                                if vals:
                                    lines.append(" ".join(vals))
                            page_texts.append("\n".join(lines))
                    finally:
                        wb.close()
            except Exception as exc:
                result["reason"] = f"Excel text extraction unavailable: {exc}"
                return result
        else:
            result["reason"] = f"Content search not applicable for format {art_u}."
            return result

        # Check PDF metadata title first
        if meta_title:
            m_meta = PublicationFamilyMatcher.match_candidate(expected_publication, meta_title, source_url)
            if m_meta.is_match:
                result["publication_matched"] = True
                result["detected_title"] = meta_title

        pub_pages: List[int] = []
        tgt_pages: List[int] = []
        matched_signals: set[str] = set()
        for idx, ptxt in enumerate(page_texts, start=1):
            p_raw_low = " ".join(ptxt.lower().split())
            p_norm = " ".join(re.sub(r"[^a-z0-9]+", " ", ptxt.lower()).split())
            if not p_norm:
                continue
            if pub_norm and pub_norm in p_norm:
                pub_pages.append(idx)
            elif pub_tokens and all(tok in p_norm for tok in pub_tokens):
                # Require close co-occurrence (all core publication tokens on the same page)
                pub_pages.append(idx)

            syn_hit = False
            for ph in target_synonym_phrases:
                if ph in p_raw_low:
                    syn_hit = True
                    matched_signals.add(ph)
            if syn_hit and any(geo in p_raw_low for geo in ("state", "states/ut", "service area", "circle", "union territory", "all india", "rajasthan", "maharashtra")):
                tgt_pages.append(idx)
            elif tgt_tokens and all(tok in p_norm for tok in tgt_tokens):
                tgt_pages.append(idx)
                matched_signals.add("all_target_tokens")

        if pub_pages:
            result["publication_matched"] = True
            result["publication_pages"] = pub_pages[:10]
            first_hit_txt = page_texts[pub_pages[0] - 1]
            # Extract the matching heading line (preserves year suffix e.g. "– 2026")
            if not result["detected_title"]:
                for ln in first_hit_txt.splitlines():
                    ln_s = " ".join(ln.split())
                    if pub_tokens and sum(1 for tk in pub_tokens if tk in ln_s.lower()) >= max(2, len(pub_tokens) - 1):
                        result["detected_title"] = ln_s[:200]
                        break
            p_str, _, ey = parse_period_and_years(f"{meta_title} {first_hit_txt[:1500]}", source_url)
            result["detected_period"] = p_str
            result["detected_year"] = ey
        elif not result["detected_title"] and page_texts:
            p_str, _, ey = parse_period_and_years(f"{meta_title} {' '.join(page_texts[:5])[:1500]}", source_url)
            result["detected_period"] = p_str
            result["detected_year"] = ey
        elif result["detected_title"] and not result["detected_period"]:
            p_str, _, ey = parse_period_and_years(meta_title, source_url)
            result["detected_period"] = p_str
            result["detected_year"] = ey

        if tgt_tokens or target_synonym_phrases:
            result["target_matched"] = bool(tgt_pages)
            result["target_pages"] = tgt_pages[:15]
            result["matched_target_signals"] = sorted(matched_signals)

        if result["publication_matched"] and result["target_matched"]:
            # Prefer reporting period from the matched target page if available
            if result["target_pages"] and art_u == "PDF":
                t_page_txt = page_texts[result["target_pages"][0] - 1]
                tp_str, _, t_ey = parse_period_and_years(t_page_txt[:1500], "")
                if tp_str and (not result["detected_period"] or "-" in tp_str):
                    result["detected_target_period"] = tp_str
                    if t_ey and not result["detected_year"]:
                        result["detected_year"] = t_ey
            result["reason"] = (
                f"Document content matched publication '{expected_publication}'"
                + (f" (pages {result['publication_pages'][:3]})" if result["publication_pages"] else " (metadata)")
                + (f" and target '{target_table}' (pages {result['target_pages'][:3]})" if (tgt_tokens or target_synonym_phrases) else "")
                + "."
            )
        elif result["publication_matched"] and not result["target_matched"]:
            if not result["text_extractable"]:
                result["reason"] = (
                    f"Publication '{expected_publication}' matched via metadata, but PDF has no extractable text layer "
                    f"(image-only/scanned PDF, {result['pdf_page_count']} pages); target table '{target_table}' requires manual/OCR check."
                )
            else:
                result["reason"] = (
                    f"Publication '{expected_publication}' matched, but target table content '{target_table}' was not found."
                )
        else:
            result["reason"] = (
                f"Publication title '{expected_publication}' was not found in document metadata or extracted text."
            )
        return result

    @classmethod
    def verify_pdf_target_content(
        cls,
        raw_bytes: bytes,
        expected_title: Optional[str],
        *,
        max_pages: int = 3,
    ) -> tuple[bool, Optional[str], str]:
        """Verify extracted PDF text matches expected publication and is not an auxiliary glossary/calendar/metadata/FAQ."""
        if not raw_bytes or not expected_title:
            return True, None, "No title verification requested."
        info = cls.inspect_document_title_and_edition(
            raw_bytes, "PDF", expected_title=expected_title, max_pages=max_pages
        )
        return info["is_valid_content"], info["detected_title"], info["reason"]

    @classmethod
    def inspect_document_title_and_edition(
        cls,
        raw_bytes: bytes,
        artifact_type: str,
        *,
        expected_title: Optional[str] = None,
        max_pages: int = 3,
    ) -> Dict[str, Any]:
        """Inspect PDF/Excel internal title, opening content, and edition/period dynamically."""
        from scrapers.discovery import parse_period_and_years

        art_u = (artifact_type or "").upper().strip()
        target_l = (expected_title or "").lower()
        non_pub_markers = (
            "annual release calendar",
            "release calendar",
            "publication calendar",
            "calendar of the dataset",
            "publication schedule",
            "release schedule",
            "national metadata structure",
            "forwarding letter",
            "glossary",
            "frequently asked question",
            "faq",
            "explainer series",
            "environment accounts",
            "corrigendum",
            "errata",
        )

        text_sample = ""
        meta_title = ""
        if art_u == "PDF":
            try:
                import fitz  # PyMuPDF

                doc = fitz.open(stream=raw_bytes, filetype="pdf")
                try:
                    meta_title = str((doc.metadata or {}).get("title") or "").strip()
                    text_sample = "\n".join(doc[i].get_text() for i in range(min(max_pages, len(doc))))
                finally:
                    doc.close()
            except Exception as exc:
                logger.debug("PDF text extraction skipped (%s)", exc)
                return {
                    "is_valid_content": True,
                    "detected_title": None,
                    "detected_period": None,
                    "detected_year": None,
                    "reason": "PDF binary valid; text extraction unavailable.",
                }
        elif art_u in ("XLSX", "XLS"):
            try:
                import openpyxl

                wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
                try:
                    parts: List[str] = []
                    for s_name in wb.sheetnames[:3]:
                        parts.append(s_name)
                        ws = wb[s_name]
                        for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                            if r_idx >= 15:
                                break
                            vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                            if vals:
                                parts.append(" ".join(vals))
                    text_sample = "\n".join(parts)
                finally:
                    wb.close()
            except Exception as exc:
                logger.debug("Excel text extraction skipped (%s)", exc)
                return {
                    "is_valid_content": True,
                    "detected_title": None,
                    "detected_period": None,
                    "detected_year": None,
                    "reason": "Excel binary valid; text extraction unavailable.",
                }

        combined_l = " ".join(f"{meta_title} {text_sample}".lower().split())
        opening_l = combined_l[:700]
        if expected_title:
            for aux in non_pub_markers:
                if aux in opening_l and aux not in target_l:
                    return {
                        "is_valid_content": False,
                        "detected_title": meta_title or None,
                        "detected_period": None,
                        "detected_year": None,
                        "reason": f"Document cover/opening text indicates non-publication/auxiliary document ('{aux}'), not '{expected_title}'.",
                    }

        first_line = next((ln.strip() for ln in text_sample.splitlines() if len(ln.strip()) > 3), "")
        detected_title = meta_title if len(meta_title) > 3 else (first_line[:200] or None)
        period_str, _, ey = parse_period_and_years(
            f"{meta_title} {text_sample[:1200]}", ""
        )
        return {
            "is_valid_content": True,
            "detected_title": detected_title,
            "detected_period": period_str,
            "detected_year": ey,
            "reason": "Document content verified.",
        }

    @classmethod
    @contextmanager
    def temporary_processing_dir(cls, prefix: str = "rbi_acq_") -> Iterator[str]:
        """Controlled temporary directory with guaranteed cleanup on exit."""
        tmp_dir = tempfile.mkdtemp(prefix=prefix)
        try:
            yield tmp_dir
        finally:
            if os.path.exists(tmp_dir):
                try:
                    shutil.rmtree(tmp_dir, ignore_errors=False)
                except Exception as exc:
                    logger.warning("Cleanup retry for temp dir %s: %s", tmp_dir, exc)
                    shutil.rmtree(tmp_dir, ignore_errors=True)

    @classmethod
    def inspect_tabular_dataset(
        cls,
        raw_bytes: bytes,
        artifact_type: str,
        *,
        expected_latest_period: Optional[str] = None,
    ) -> DatasetInspectionResult:
        """Inspect XLSX/CSV bytes in memory for data row count, reporting periods, and completeness."""
        art_u = (artifact_type or "").upper().strip()
        if art_u not in ("XLSX", "XLS", "CSV"):
            return DatasetInspectionResult(is_complete=True, details={"skipped_format": art_u})

        rows_by_sheet: List[Tuple[str, List[Tuple[Any, ...]]]] = []
        try:
            if art_u in ("XLSX", "XLS"):
                import openpyxl

                wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
                try:
                    for sname in wb.sheetnames:
                        ws = wb[sname]
                        rows_by_sheet.append((sname, list(ws.iter_rows(values_only=True))))
                finally:
                    wb.close()
            else:
                text = raw_bytes.decode("utf-8", errors="replace")
                reader = csv.reader(io.StringIO(text))
                rows_by_sheet.append(("CSV", [tuple(r) for r in reader]))
        except Exception as exc:
            return DatasetInspectionResult(
                is_complete=False,
                error=f"Failed to parse {art_u} dataset: {exc}",
            )

        period_col_keywords = ("month", "year", "date", "period", "quarter", "fy", "time")
        sheets = [s for s, _ in rows_by_sheet]
        period_columns: List[str] = []
        parsed_periods: List[Tuple[int, int, str]] = []
        total_data_rows = 0

        for _sname, rows in rows_by_sheet:
            if not rows:
                continue
            period_col_indices: set[int] = set()
            header_idx: Optional[int] = None
            for r_idx, row in enumerate(rows[:25]):
                row_strs = [str(c).strip() if c is not None else "" for c in row]
                non_empty = [s for s in row_strs if s]
                if len(non_empty) >= 2:
                    for c_idx, cell_s in enumerate(row_strs):
                        low_c = cell_s.lower()
                        if any(k in low_c for k in period_col_keywords) and len(cell_s) <= 40:
                            period_col_indices.add(c_idx)
                            if cell_s not in period_columns:
                                period_columns.append(cell_s)
                    if period_col_indices:
                        header_idx = r_idx
                        break

            start_row = (header_idx + 1) if header_idx is not None else 0
            for row in rows[start_row:]:
                non_empty_cells = [c for c in row if c is not None and str(c).strip() != ""]
                if not non_empty_cells:
                    continue
                first_str = str(non_empty_cells[0]).strip().lower()
                if len(non_empty_cells) == 1 and (first_str.startswith("note") or first_str.startswith("source")):
                    continue

                row_has_period = False
                cols_to_scan = sorted(period_col_indices) if period_col_indices else list(range(min(4, len(row))))
                for c_idx in cols_to_scan:
                    if c_idx < len(row):
                        pt = parse_period_token(row[c_idx])
                        if pt is not None:
                            parsed_periods.append(pt)
                            row_has_period = True

                # Count rows that contain either numeric data or a parsed period
                has_numeric = any(isinstance(c, (int, float)) for c in non_empty_cells)
                if row_has_period or (len(non_empty_cells) >= 2 and has_numeric):
                    total_data_rows += 1

        if total_data_rows == 0:
            return DatasetInspectionResult(
                is_complete=False,
                total_data_rows=0,
                sheets=sheets,
                period_columns=period_columns,
                error="INCOMPLETE_DATASET: Workbook contains no data rows (empty or header-only).",
            )

        distinct_map: Dict[str, Tuple[int, int, str]] = {}
        for pt in parsed_periods:
            distinct_map[pt[2]] = pt

        sorted_periods = sorted(distinct_map.values(), key=lambda x: (x[0], x[1]))
        min_p = sorted_periods[0][2] if sorted_periods else None
        max_p_tuple = sorted_periods[-1] if sorted_periods else None
        max_p = max_p_tuple[2] if max_p_tuple else None

        expected_tuple = parse_period_token(expected_latest_period) if expected_latest_period else None
        if expected_tuple and max_p_tuple:
            # Compare (year, month) when both have month, else compare year
            if expected_tuple[1] > 0 and max_p_tuple[1] > 0:
                is_behind = (max_p_tuple[0], max_p_tuple[1]) < (expected_tuple[0], expected_tuple[1])
            else:
                is_behind = max_p_tuple[0] < expected_tuple[0]
            if is_behind:
                return DatasetInspectionResult(
                    is_complete=False,
                    total_data_rows=total_data_rows,
                    sheets=sheets,
                    period_columns=period_columns,
                    distinct_periods_count=len(sorted_periods),
                    min_period=min_p,
                    max_period=max_p,
                    latest_year=max_p_tuple[0],
                    latest_month=max_p_tuple[1] or None,
                    error=(
                        f"INCOMPLETE_DATASET: Exported max period '{max_p}' is older than "
                        f"source-advertised latest period '{expected_tuple[2]}'."
                    ),
                )

        return DatasetInspectionResult(
            is_complete=True,
            total_data_rows=total_data_rows,
            sheets=sheets,
            period_columns=period_columns,
            distinct_periods_count=len(sorted_periods),
            min_period=min_p,
            max_period=max_p,
            latest_year=max_p_tuple[0] if max_p_tuple else None,
            latest_month=(max_p_tuple[1] or None) if max_p_tuple else None,
            details={
                "min_period": min_p,
                "max_period": max_p,
                "total_data_rows": total_data_rows,
                "distinct_periods_count": len(sorted_periods),
                "sheets": sheets,
            },
        )

    @classmethod
    def _independent_sha256(cls, raw_bytes: bytes) -> str:
        """Independently compute SHA-256 by streaming chunks over a memoryview."""
        hasher = hashlib.new("sha256")
        view = memoryview(raw_bytes)
        chunk_size = 65536
        for offset in range(0, len(view), chunk_size):
            hasher.update(view[offset : offset + chunk_size])
        return hasher.hexdigest()

    @staticmethod
    def _decode_csv_bytes(raw_bytes: bytes) -> Tuple[str, str]:
        """Safely decode CSV bytes across common encodings without crashing."""
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                return raw_bytes.decode(enc), enc
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("utf-8", errors="replace"), "utf-8-replace"

    @staticmethod
    def _extract_units_from_text(text: str) -> List[str]:
        """Extract common statistical unit indicators from workbook/document text."""
        if not text:
            return []
        patterns = [
            r"\b(?:rupees|rs\.?|inr)\s+in\s+(?:crore|crores|lakh|lakhs|million|billion)\b",
            r"\bin\s+(?:crore|crores|lakh|lakhs|thousand|million|billion|per\s*cent|percentage|%)\b",
            r"\(\s*(?:crore|crores|lakh|lakhs|per\s*cent|%|number|nos\.?)\s*\)",
        ]
        found: List[str] = []
        for pat in patterns:
            for m in re.finditer(pat, text, re.IGNORECASE):
                val = " ".join(m.group(0).split())
                if val.lower() not in {x.lower() for x in found}:
                    found.append(val)
                if len(found) >= 5:
                    return found
        return found

    @staticmethod
    def _normalize_semantic_tokens(text: str) -> set[str]:
        """Normalize text for generic semantic matching (abbreviations, plurals, hyphens)."""
        if not text:
            return set()
        t = text.lower()
        t = re.sub(r"[-_/()\[\]:,;]+", " ", t)
        replacements = {
            "scbs": "scheduled commercial banks",
            "scb": "scheduled commercial bank",
            "govt": "government",
            "dept": "department",
            "stats": "statistics",
            "stat": "statistics",
            "est": "estimates",
            "pct": "percent",
            "per cent": "percent",
            "no.": "number",
            "nos": "number",
            "bsr": "basic statistical return",
        }
        for k, v in replacements.items():
            t = re.sub(rf"\b{re.escape(k)}\b", v, t)
        stopwords = {
            "the", "and", "for", "with", "from", "into", "according", "table",
            "no", "of", "in", "on", "to", "by", "as", "at", "or", "an", "a",
            "report", "data", "section", "publication", "annual", "monthly",
            "quarterly", "weekly", "daily", "latest", "available",
        }
        tokens: set[str] = set()
        for tok in t.split():
            if len(tok) <= 2 or tok in stopwords or tok.isdigit():
                continue
            if tok.endswith("ies") and len(tok) > 4:
                tok = tok[:-3] + "y"
            elif tok.endswith("s") and not tok.endswith("ss") and len(tok) > 4:
                tok = tok[:-1]
            tokens.add(tok)
        return tokens

    @staticmethod
    def _extract_explicit_table_number(text: str) -> Optional[str]:
        """Extract explicit table number token like '2.2' or '149' from a heading/title."""
        if not text:
            return None
        m = re.search(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b", text, re.IGNORECASE)
        if m:
            return m.group(1)
        m2 = re.search(r"\btable\s*(?:no\.?)?\s*(\d{1,4})\b", text, re.IGNORECASE)
        return m2.group(1) if m2 else None

    @classmethod
    def _evaluate_semantic_relevance(
        cls,
        *,
        expected_title: Optional[str],
        table_name: Optional[str],
        publication_keywords: Optional[str],
        extracted_title: str,
        extracted_text: str,
        candidate_title: Optional[str],
    ) -> Tuple[str, str]:
        """Return (status: 'PASS'|'FAIL'|'NEEDS_REVIEW'|'UNVERIFIED', detail)."""
        context_parts = [p for p in (expected_title, table_name, publication_keywords) if p and p.strip()]
        if not context_parts:
            return "UNVERIFIED", "No table title/target context configured for semantic verification."

        # Exact table number conflict check when both configured context and document specify a table number
        expected_num = cls._extract_explicit_table_number(expected_title or "") or cls._extract_explicit_table_number(table_name or "")
        doc_num = cls._extract_explicit_table_number(extracted_title) or cls._extract_explicit_table_number(extracted_text[:600])
        if expected_num and doc_num and expected_num != doc_num:
            return "FAIL", f"TABLE_NUMBER_MISMATCH: Expected Table {expected_num}, but document contains Table {doc_num}."

        expected_tokens = cls._normalize_semantic_tokens(" ".join(context_parts))
        if not expected_tokens:
            return "UNVERIFIED", "Configured table context had no significant semantic tokens."

        doc_tokens = cls._normalize_semantic_tokens(f"{candidate_title or ''} {extracted_title} {extracted_text[:1500]}")
        overlap = sorted(expected_tokens & doc_tokens)
        ratio = len(overlap) / max(1, len(expected_tokens))

        if (expected_num and doc_num and expected_num == doc_num and len(overlap) >= 1) or len(overlap) >= 2 or ratio >= 0.35:
            return "PASS", f"Matched {len(overlap)}/{len(expected_tokens)} semantic tokens ({', '.join(overlap[:6])})."

        if len(overlap) == 1:
            return "NEEDS_REVIEW", f"Low semantic overlap ({len(overlap)}/{len(expected_tokens)}: {overlap[0]}); manual review recommended."

        return "NEEDS_REVIEW", "Document format is valid, but extracted content shares insufficient semantic overlap with configured table."

    @staticmethod
    def _verify_series_identity(
        *,
        expected_title: Optional[str],
        table_name: Optional[str],
        publication_keywords: Optional[str],
        extracted_title: str,
        sheets: Optional[List[str]] = None,
        headers: Optional[List[str]] = None,
        filename: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Verify that extracted workbook series/geography/table number matches configured HBS table."""
        exp_ctx = " ".join(
            p.strip() for p in (expected_title or "", table_name or "", publication_keywords or "") if p and p.strip()
        ).lower()
        if not exp_ctx:
            return True, ""

        doc_ctx = " ".join(
            [
                extracted_title or "",
                " ".join(sheets or []),
                " ".join(headers or []),
                filename or "",
            ]
        ).lower()
        if not doc_ctx.strip():
            return True, ""

        # 1. Explicit table number check (e.g. Table No. 2.3 vs Table No. 2.1)
        m_exp_t = re.search(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b", exp_ctx)
        m_doc_t = re.search(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b", doc_ctx)
        if m_exp_t and m_doc_t and m_exp_t.group(1) != m_doc_t.group(1):
            return False, (
                f"CANDIDATE_MISMATCH: Expected Table No. {m_exp_t.group(1)}, "
                f"but workbook is Table No. {m_doc_t.group(1)}."
            )

        # 2. CPI series & geography verification (inspect full workbook context across all sheets)
        doc_without_exclusions = re.sub(r"\bexcluding\s+[^#(\n]+", " ", doc_ctx)
        if "excluding food" in doc_ctx or "cpi core" in doc_ctx:
            for excl_series in ("food and beverages", "fuel and light", "housing", "general"):
                if (
                    excl_series in exp_ctx
                    and "excluding food" not in exp_ctx
                    and "core" not in exp_ctx
                    and excl_series not in doc_without_exclusions
                ):
                    return False, (
                        f"CANDIDATE_MISMATCH: Configured table expects CPI '{excl_series}', "
                        f"but downloaded workbook is '{extracted_title or (sheets[0] if sheets else 'CPI Core')}'."
                    )

        if ("state-wise" in exp_ctx or "state wise" in exp_ctx) and "all india" not in exp_ctx:
            if "all india" in doc_ctx and "state" not in " ".join(headers or []).lower():
                return False, (
                    f"CANDIDATE_MISMATCH: Configured table expects State-Wise series, "
                    f"but downloaded workbook is All India ('{extracted_title}')."
                )

        if "all india" in exp_ctx and "state-wise" not in exp_ctx and "state wise" not in exp_ctx:
            if "state-wise" in doc_ctx or "state wise" in doc_ctx:
                return False, (
                    f"CANDIDATE_MISMATCH: Configured table expects All India series, "
                    f"but downloaded workbook is State-Wise ('{extracted_title}')."
                )

        for worker_series in ("agricultural labourer", "industrial workers", "rural labourer", "wholesale price", "house price", "wage rates", "gold and silver"):
            if (worker_series in exp_ctx and worker_series not in doc_ctx) or (worker_series in doc_ctx and worker_series not in exp_ctx):
                return False, (
                    f"CANDIDATE_MISMATCH: Publication series mismatch for '{worker_series}' "
                    f"(extracted='{extracted_title}')."
                )

        return True, ""

    @classmethod
    def verify_acquisition_integrity(
        cls,
        raw_bytes: Optional[bytes],
        *,
        mime_type: Optional[str] = None,
        filename: Optional[str] = None,
        http_status: Optional[int] = None,
        expected_title: Optional[str] = None,
        candidate_title: Optional[str] = None,
        source_url: Optional[str] = None,
        acquisition_method: Optional[str] = None,
        expected_period: Optional[str] = None,
        require_period_match: bool = False,
        max_bytes: Optional[int] = None,
        table_name: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        strict_semantic: bool = False,
    ) -> HashIntegrityVerificationResult:
        """Perform strict pre-hash content validation, relevance/period checks, and independent SHA-256 verification."""
        now_iso = datetime.now(timezone.utc).isoformat()
        pub_label = candidate_title or expected_title
        ct_str = str(mime_type or "")

        validation_checks: List[Dict[str, str]] = []
        evidence_payload: Dict[str, Any] = {
            "worksheet_names_or_page_info": {},
            "relevant_headers": [],
            "representative_rows": [],
            "extracted_document_title": "",
            "extracted_reporting_period": None,
            "units": [],
            "validation_checks": validation_checks,
        }

        def _fail(status_label: str, reason: str, art_fmt: str = "UNKNOWN", content_res: str = "", title_res: str = "NOT_APPLICABLE", period_res: str = "NOT_APPLICABLE", needs_review_flag: bool = False) -> HashIntegrityVerificationResult:
            return HashIntegrityVerificationResult(
                verification_status=status_label,
                valid=False,
                needs_review=needs_review_flag,
                sha256=None,
                independent_sha256=None,
                hashes_match=False,
                file_size=len(raw_bytes) if raw_bytes else 0,
                detected_format=art_fmt,
                content_type=ct_str,
                content_validation_result=content_res or f"{status_label}: {reason}",
                title_matching_result=title_res,
                reporting_period_result=period_res,
                publication_title=pub_label,
                source_url=source_url,
                acquisition_method=acquisition_method,
                acquired_at=now_iso,
                error=reason,
                evidence=evidence_payload,
            )

        if http_status is not None and http_status >= 400:
            return _fail("FAILED", f"HTTP error status {http_status} received during acquisition.")

        if not raw_bytes or len(raw_bytes) == 0:
            return _fail("REJECTED", "Empty document payload (0 bytes).", art_fmt="EMPTY")

        limit_bytes = max_bytes if max_bytes is not None else get_max_download_size_bytes()
        file_size = len(raw_bytes)
        if file_size > limit_bytes:
            return _fail("REJECTED", f"Document size ({file_size} bytes) exceeds maximum allowed ({limit_bytes} bytes).")

        is_sig_valid, art_type, sig_err = validate_document_artifact(
            raw_bytes,
            mime_type=ct_str,
            filename=filename or "",
        )
        art_u = (art_type or "UNKNOWN").upper()
        if not is_sig_valid:
            validation_checks.append({
                "name": "Format Signature",
                "category": "integrity",
                "status": "FAIL",
                "detail": sig_err or f"Invalid document format ({art_u}).",
            })
            return _fail("REJECTED", sig_err or f"Invalid document format ({art_u}).", art_fmt=art_u)
        validation_checks.append({
            "name": "Format Signature",
            "category": "integrity",
            "status": "PASS",
            "detail": f"Valid {art_u} format signature ({file_size} bytes).",
        })
        # Normalize effective content-type from actual verified format (never keep stale text/html for a real PDF/XLSX)
        if art_u == "PDF" and (not ct_str or "html" in ct_str.lower() or "csv" in ct_str.lower()):
            ct_str = "application/pdf"
        elif art_u == "XLSX" and (not ct_str or "html" in ct_str.lower()):
            ct_str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif art_u == "XLS" and (not ct_str or "html" in ct_str.lower()):
            ct_str = "application/vnd.ms-excel"
        elif art_u == "CSV" and (not ct_str or "html" in ct_str.lower()):
            ct_str = "text/csv"

        # Deep structural content validation per document format
        extracted_text_sample = ""
        extracted_doc_title = ""
        content_summary = f"PASSED: Valid {art_u} signature"

        pdf_metadata_title = ""
        if art_u == "XLSX":
            import openpyxl

            try:
                wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
                try:
                    sheets = list(wb.sheetnames)
                    if not sheets:
                        validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": "XLSX workbook contains no worksheets."})
                        return _fail("REJECTED", "EMPTY_WORKBOOK: XLSX workbook contains no worksheets.", art_fmt=art_u)
                    non_empty_rows = 0
                    max_cols = 0
                    sample_parts: List[str] = []
                    header_candidates: List[List[str]] = []
                    rep_rows: List[List[str]] = []
                    for s_name in sheets:
                        ws = wb[s_name]
                        sample_parts.append(s_name)
                        sheet_rows = 0
                        for r_idx, row_vals in enumerate(ws.iter_rows(values_only=True)):
                            cleaned = [str(v).strip() for v in row_vals if v is not None and str(v).strip() != ""]
                            if cleaned:
                                non_empty_rows += 1
                                sheet_rows += 1
                                max_cols = max(max_cols, len(cleaned))
                                if not extracted_doc_title and len(cleaned) <= 3 and len(" ".join(cleaned)) >= 6:
                                    extracted_doc_title = " ".join(cleaned)[:300]
                                if len(cleaned) >= 2 and r_idx < 15 and len(header_candidates) < 6:
                                    header_candidates.append(cleaned[:12])
                                elif len(rep_rows) < 5 and len(cleaned) >= 2:
                                    rep_rows.append(cleaned[:12])
                                if r_idx < 25:
                                    sample_parts.append(" ".join(cleaned))
                            if sheet_rows >= 50 and r_idx >= 50:
                                break
                    if non_empty_rows < 2 or max_cols < 2:
                        validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": f"Worksheet '{sheets[0]}' lacks meaningful tabular rows/columns (rows={non_empty_rows}, cols={max_cols})."})
                        return _fail(
                            "REJECTED",
                            f"EMPTY_WORKBOOK: XLSX worksheet '{sheets[0]}' lacks meaningful tabular rows/columns (rows={non_empty_rows}, cols={max_cols}).",
                            art_fmt=art_u,
                        )
                    extracted_text_sample = " ".join(sample_parts)
                    evidence_payload["worksheet_names_or_page_info"] = {"sheets": sheets, "sheet_count": len(sheets), "non_empty_rows_sampled": non_empty_rows, "max_cols": max_cols}
                    evidence_payload["relevant_headers"] = header_candidates[0] if header_candidates else []
                    evidence_payload["representative_rows"] = rep_rows
                    evidence_payload["extracted_document_title"] = extracted_doc_title
                    evidence_payload["units"] = cls._extract_units_from_text(extracted_text_sample)
                    content_summary = f"PASSED: Valid XLSX ({len(sheets)} sheet(s), >= {non_empty_rows} non-empty rows, {max_cols} cols)"
                    validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "PASS", "detail": content_summary})
                finally:
                    wb.close()
            except Exception as exc:
                validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": f"Failed to open XLSX workbook: {exc}"})
                return _fail("REJECTED", f"CORRUPT_XLSX: Failed to open XLSX workbook: {exc}", art_fmt="INVALID_EXCEL")

        elif art_u == "XLS":
            import xlrd

            try:
                wb_xls = xlrd.open_workbook(file_contents=raw_bytes)
                sheets = wb_xls.sheet_names()
                if not sheets:
                    return _fail("REJECTED", "EMPTY_WORKBOOK: XLS workbook contains no worksheets.", art_fmt=art_u)
                sh = wb_xls.sheet_by_index(0)
                non_empty_rows = 0
                max_cols = 0
                sample_parts = []
                for r_idx in range(min(sh.nrows, 100)):
                    cleaned = [str(sh.cell_value(r_idx, c_idx)).strip() for c_idx in range(sh.ncols) if str(sh.cell_value(r_idx, c_idx)).strip()]
                    if cleaned:
                        non_empty_rows += 1
                        max_cols = max(max_cols, len(cleaned))
                        if r_idx < 15:
                            sample_parts.append(" ".join(cleaned))
                if non_empty_rows < 2 or max_cols < 2:
                    validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": f"XLS worksheet '{sheets[0]}' lacks meaningful tabular data."})
                    return _fail(
                        "REJECTED",
                        f"EMPTY_WORKBOOK: XLS worksheet '{sheets[0]}' lacks meaningful tabular data.",
                        art_fmt=art_u,
                    )
                extracted_text_sample = " ".join(sample_parts)
                evidence_payload["worksheet_names_or_page_info"] = {"sheets": sheets, "sheet_count": len(sheets), "non_empty_rows_sampled": non_empty_rows, "max_cols": max_cols}
                evidence_payload["extracted_document_title"] = sample_parts[0][:300] if sample_parts else ""
                evidence_payload["units"] = cls._extract_units_from_text(extracted_text_sample)
                content_summary = f"PASSED: Valid XLS ({len(sheets)} sheet(s), >= {non_empty_rows} non-empty rows, {max_cols} cols)"
                validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "PASS", "detail": content_summary})
            except Exception as exc:
                validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": f"Failed to open XLS workbook: {exc}"})
                return _fail("REJECTED", f"CORRUPT_XLS: Failed to open XLS workbook: {exc}", art_fmt="INVALID_EXCEL")

        elif art_u == "PDF":
            head_low = raw_bytes[:1024].lower()
            if b"%pdf-" not in head_low:
                validation_checks.append({"name": "PDF Signature", "category": "integrity", "status": "FAIL", "detail": "Missing %PDF- header signature within permitted header range."})
                return _fail("REJECTED", "INVALID_PDF_SIGNATURE: Missing %PDF- header signature.", art_fmt="INVALID_PDF")
            if b"<html" in head_low or b"<!doctype" in head_low:
                validation_checks.append({"name": "PDF Signature", "category": "integrity", "status": "FAIL", "detail": "HTML page disguised as PDF."})
                return _fail("REJECTED", "HTML_DISGUISED_AS_PDF: HTML content detected instead of PDF.", art_fmt="HTML")
            if b"%%EOF" not in raw_bytes[-2048:]:
                validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": "PDF document is incomplete (missing %%EOF trailer)."})
                return _fail(
                    "REJECTED",
                    "TRUNCATED_PDF: PDF document is incomplete (missing %%EOF trailer).",
                    art_fmt="INVALID_PDF",
                )
            try:
                import fitz

                doc = fitz.open(stream=raw_bytes, filetype="pdf")
                try:
                    page_count = len(doc)
                    if page_count < 1:
                        validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": "PDF contains 0 pages."})
                        return _fail("REJECTED", "EMPTY_PDF: PDF contains 0 pages.", art_fmt="INVALID_PDF")
                    pdf_metadata_title = ((doc.metadata or {}).get("title") or "").strip()
                    pages_text = [doc[i].get_text() or "" for i in range(min(5, page_count))]
                    extracted_text_sample = "\n".join(pages_text).strip()
                    if not extracted_text_sample and page_count == 1 and len(raw_bytes) < 200:
                        validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": "PDF contains no readable content."})
                        return _fail("REJECTED", "EMPTY_PDF: PDF contains no readable content.", art_fmt="INVALID_PDF")
                    non_empty_lines = [ln.strip() for ln in extracted_text_sample.splitlines() if ln.strip()]
                    extracted_doc_title = pdf_metadata_title or (non_empty_lines[0][:300] if non_empty_lines else "")
                    evidence_payload["worksheet_names_or_page_info"] = {"page_count": page_count, "pdf_title": pdf_metadata_title}
                    evidence_payload["relevant_headers"] = non_empty_lines[:3]
                    evidence_payload["representative_rows"] = [[ln[:200]] for ln in non_empty_lines[3:8]]
                    evidence_payload["extracted_document_title"] = extracted_doc_title
                    evidence_payload["units"] = cls._extract_units_from_text(extracted_text_sample)
                    try:
                        from scrapers.discovery import classify_publication_metadata

                        pub_meta = classify_publication_metadata(
                            title=f"{pdf_metadata_title} {candidate_title or ''}".strip(),
                            extracted_text=extracted_text_sample,
                            url=source_url or "",
                        )
                        evidence_payload["document_classification"] = pub_meta
                        evidence_payload["document_type"] = pub_meta.get("document_type")
                        evidence_payload["document_type_label"] = pub_meta.get("document_type_label")
                        evidence_payload["estimation_methodology"] = pub_meta.get("estimation_methodology")
                        evidence_payload["is_extrapolated"] = pub_meta.get("is_extrapolated")
                        evidence_payload["methodology_note"] = pub_meta.get("methodology_note")
                        evidence_payload["has_niti_attribution"] = pub_meta.get("has_niti_attribution")
                        if pub_meta.get("data_period"):
                            evidence_payload["data_period"] = pub_meta["data_period"]
                        if pub_meta.get("publication_date_text"):
                            evidence_payload["publication_date_text"] = pub_meta["publication_date_text"]
                    except Exception as meta_exc:
                        logger.debug("Publication metadata classification skipped: %s", meta_exc)
                    content_summary = f"PASSED: Valid PDF ({page_count} page(s), {len(extracted_text_sample)} extracted chars)"
                    validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "PASS", "detail": content_summary})
                finally:
                    doc.close()
            except Exception as exc:
                validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": f"Failed to parse PDF structure: {exc}"})
                return _fail("REJECTED", f"CORRUPT_PDF: Failed to parse PDF structure: {exc}", art_fmt="INVALID_PDF")

            if expected_title and expected_title.strip().lower() not in ("latest", "latest_available"):
                pdf_ok, _detected_heading, pdf_reason = cls.verify_pdf_target_content(raw_bytes, expected_title)
                if not pdf_ok:
                    validation_checks.append({"name": "PDF Target Content", "category": "data", "status": "FAIL", "detail": pdf_reason})
                    return _fail("REJECTED", pdf_reason, art_fmt=art_u, content_res=content_summary, title_res=f"REJECTED: {pdf_reason}")

        elif art_u == "CSV":
            try:
                text, decoded_enc = cls._decode_csv_bytes(raw_bytes)
                stripped_lead = text.lstrip().lower()
                if stripped_lead.startswith("{") or stripped_lead.startswith("["):
                    validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": "JSON payload disguised as CSV."})
                    return _fail("REJECTED", "JSON_NOT_CSV: JSON content returned instead of CSV.", art_fmt="JSON")
                if stripped_lead.startswith("<?xml") or stripped_lead.startswith("<!doctype") or stripped_lead.startswith("<html") or stripped_lead.startswith("<body"):
                    validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": "HTML/XML payload disguised as CSV."})
                    return _fail("REJECTED", "HTML_OR_XML_NOT_CSV: HTML/XML content returned instead of CSV.", art_fmt="HTML")

                rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
                if len(rows) < 2 or max(len(r) for r in rows) < 2:
                    validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "FAIL", "detail": "CSV lacks meaningful tabular rows/columns."})
                    return _fail("REJECTED", "EMPTY_CSV: CSV lacks meaningful tabular rows/columns.", art_fmt=art_u)
                extracted_text_sample = " ".join(" ".join(r) for r in rows[:15])
                evidence_payload["worksheet_names_or_page_info"] = {"row_count": len(rows), "encoding": decoded_enc, "col_count": max(len(r) for r in rows)}
                evidence_payload["relevant_headers"] = [c.strip() for c in rows[0][:12]]
                evidence_payload["representative_rows"] = [[c.strip() for c in r[:12]] for r in rows[1:6]]
                evidence_payload["extracted_document_title"] = " ".join(rows[0])[:300]
                evidence_payload["units"] = cls._extract_units_from_text(extracted_text_sample)
                content_summary = f"PASSED: Valid CSV ({len(rows)} rows, encoding={decoded_enc})"
                validation_checks.append({"name": "Structural Integrity", "category": "data", "status": "PASS", "detail": content_summary})
            except Exception as exc:
                validation_checks.append({"name": "Structural Integrity", "category": "integrity", "status": "FAIL", "detail": f"Failed to parse CSV: {exc}"})
                return _fail("REJECTED", f"CORRUPT_CSV: Failed to parse CSV: {exc}", art_fmt=art_u)

        # Publication title relevance verification
        title_res_str = "NOT_APPLICABLE"
        if expected_title and expected_title.strip().lower() not in ("latest", "latest_available") and candidate_title:
            from scrapers.discovery import PublicationFamilyMatcher

            # Preserve explicit user-selected Hindi candidate during manual/interactive validation
            effective_expected = (
                f"{expected_title} (Hindi)"
                if "hindi" in candidate_title.lower() and "hindi" not in expected_title.lower()
                else expected_title
            )
            m_res = PublicationFamilyMatcher.match_candidate(
                effective_expected,
                candidate_title,
                source_url or "",
                pdf_title=pdf_metadata_title or None,
                extracted_text=extracted_text_sample or None,
            )
            if not m_res.is_match and m_res.match_type != "CONFLICT" and (extracted_text_sample or pdf_metadata_title):
                # Inspect actual document content/headers when link title alone was insufficient
                m_content = PublicationFamilyMatcher.match_candidate(
                    effective_expected,
                    f"{candidate_title} {pdf_metadata_title} {extracted_text_sample[:600]}",
                    source_url or "",
                    pdf_title=pdf_metadata_title or None,
                    extracted_text=extracted_text_sample or None,
                )
                if m_content.is_match:
                    m_res = m_content
            if not m_res.is_match:
                logger.warning(
                    "Artifact TITLE_MISMATCH | filename=%s | listing_title=%s | pdf_title=%s | target=%s | matched=%s | missing=%s | reason=%s",
                    (source_url or "").rsplit("/", 1)[-1],
                    candidate_title,
                    pdf_metadata_title,
                    effective_expected,
                    m_res.matched_terms,
                    m_res.missing_terms,
                    m_res.match_reason,
                )
                validation_checks.append({"name": "Title & Table Number Match", "category": "data", "status": "FAIL", "detail": m_res.match_reason})
                return _fail(
                    "REJECTED",
                    f"TITLE_MISMATCH: {m_res.match_reason}",
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=f"REJECTED: {m_res.match_reason}",
                )
            title_res_str = f"MATCHED ({m_res.confidence_score:.2f}): {m_res.match_reason}"
            validation_checks.append({"name": "Title & Table Number Match", "category": "data", "status": "PASS", "detail": title_res_str})

        # Series & publication identity verification (before hashing)
        sheets_list = (evidence_payload.get("worksheet_names_or_page_info") or {}).get("sheets") or []
        headers_list = evidence_payload.get("relevant_headers") or []
        id_ok, id_err = cls._verify_series_identity(
            expected_title=expected_title,
            table_name=table_name,
            publication_keywords=publication_keywords,
            extracted_title=evidence_payload.get("extracted_document_title", "") or pdf_metadata_title or (candidate_title or ""),
            sheets=sheets_list,
            headers=headers_list,
            filename=filename,
        )
        if not id_ok:
            validation_checks.append({"name": "Publication Identity", "category": "data", "status": "FAIL", "detail": id_err})
            return _fail(
                "CANDIDATE_MISMATCH",
                id_err,
                art_fmt=art_u,
                content_res=content_summary,
                title_res=f"REJECTED: {id_err}",
            )

        # Generic semantic relevance verification
        sem_status, sem_detail = cls._evaluate_semantic_relevance(
            expected_title=expected_title,
            table_name=table_name,
            publication_keywords=publication_keywords,
            extracted_title=evidence_payload.get("extracted_document_title", "") or pdf_metadata_title,
            extracted_text=extracted_text_sample,
            candidate_title=candidate_title,
        )
        validation_checks.append({"name": "Semantic Data Relevance", "category": "data", "status": sem_status, "detail": sem_detail})
        if sem_status == "FAIL":
            return _fail(
                "REJECTED",
                sem_detail,
                art_fmt=art_u,
                content_res=content_summary,
                title_res=title_res_str,
            )
        if sem_status == "NEEDS_REVIEW" and strict_semantic:
            return _fail(
                "NEEDS_REVIEW",
                sem_detail,
                art_fmt=art_u,
                content_res=content_summary,
                title_res=title_res_str,
                needs_review_flag=True,
            )

        # Reporting period verification
        period_res_str = "NOT_APPLICABLE"
        from scrapers.discovery import parse_period_and_years

        found_p, found_sy, found_ey = parse_period_and_years(
            f"{candidate_title or ''} {extracted_text_sample[:1000]}",
            source_url or "",
        )
        found_yr = found_ey or found_sy
        doc_cls_period = evidence_payload.get("data_period")
        evidence_payload["extracted_reporting_period"] = doc_cls_period or found_p or (str(found_yr) if found_yr else None)

        if expected_period:
            exp_p, exp_sy, exp_ey = parse_period_and_years(expected_period)
            exp_yr = exp_ey or exp_sy
            if exp_yr and found_yr and int(exp_yr) != int(found_yr):
                msg = f"PERIOD_MISMATCH: Expected reporting period '{expected_period}', found '{found_p or found_yr}'."
                validation_checks.append({"name": "Reporting Period Extraction", "category": "data", "status": "FAIL", "detail": msg})
                return _fail(
                    "REJECTED",
                    msg,
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=title_res_str,
                    period_res=f"REJECTED: {msg}",
                )
            if require_period_match and not (found_p or found_yr):
                msg = f"PERIOD_MISSING: Required reporting period '{expected_period}' could not be verified from document or metadata."
                validation_checks.append({"name": "Reporting Period Extraction", "category": "data", "status": "FAIL", "detail": msg})
                return _fail(
                    "REJECTED",
                    msg,
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=title_res_str,
                    period_res=f"REJECTED: {msg}",
                )
            period_res_str = f"MATCHED: {found_p or found_yr}" if (found_p or found_yr) else f"UNSPECIFIED (expected {expected_period})"
            validation_checks.append({
                "name": "Reporting Period Extraction",
                "category": "data",
                "status": "PASS" if (found_p or found_yr) else "UNVERIFIED",
                "detail": period_res_str,
            })
        elif found_p or found_yr:
            validation_checks.append({
                "name": "Reporting Period Extraction",
                "category": "data",
                "status": "PASS",
                "detail": f"Extracted reporting period: {found_p or found_yr}",
            })
        else:
            validation_checks.append({
                "name": "Reporting Period Extraction",
                "category": "data",
                "status": "UNVERIFIED",
                "detail": "No reporting period token detected in extracted sample.",
            })

        # Canonical content fingerprint for XLSX, PDF, and CSV (deterministic across metadata/packaging changes)
        canonical_hash: Optional[str] = None
        if art_u == "XLSX":
            try:
                import time as _t_can
                from services.excel_diff_service import ExcelDiffService

                _tc0 = _t_can.perf_counter()
                canonical_hash = ExcelDiffService.compute_canonical_content_hash(raw_bytes)
                evidence_payload["canonicalization_ms"] = int((_t_can.perf_counter() - _tc0) * 1000)
                validation_checks.append({
                    "name": "Canonical Content Fingerprint",
                    "category": "integrity",
                    "status": "PASS",
                    "detail": f"Canonical XLSX content SHA-256={canonical_hash[:12]}...",
                })
            except Exception as can_exc:
                validation_checks.append({
                    "name": "Canonical Content Fingerprint",
                    "category": "integrity",
                    "status": "FAIL",
                    "detail": f"Failed to canonicalize XLSX content: {can_exc}",
                })
                return _fail(
                    "REJECTED",
                    f"CANONICALIZATION_FAILED: {can_exc}",
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=title_res_str,
                    period_res=period_res_str,
                )
        elif art_u == "PDF":
            try:
                import time as _t_can

                _tc0 = _t_can.perf_counter()
                canonical_hash = cls.compute_pdf_canonical_hash(raw_bytes)
                evidence_payload["canonicalization_ms"] = int((_t_can.perf_counter() - _tc0) * 1000)
                if canonical_hash:
                    validation_checks.append({
                        "name": "Canonical Content Fingerprint",
                        "category": "integrity",
                        "status": "PASS",
                        "detail": f"Canonical PDF content SHA-256={canonical_hash[:12]}...",
                    })
            except Exception as can_exc:
                validation_checks.append({
                    "name": "Canonical Content Fingerprint",
                    "category": "integrity",
                    "status": "FAIL",
                    "detail": f"Failed to canonicalize PDF content: {can_exc}",
                })
                return _fail(
                    "REJECTED",
                    f"CANONICALIZATION_FAILED: {can_exc}",
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=title_res_str,
                    period_res=period_res_str,
                )
        elif art_u == "CSV":
            try:
                import time as _t_can

                _tc0 = _t_can.perf_counter()
                canonical_hash = cls.compute_csv_canonical_hash(raw_bytes)
                evidence_payload["canonicalization_ms"] = int((_t_can.perf_counter() - _tc0) * 1000)
                validation_checks.append({
                    "name": "Canonical Content Fingerprint",
                    "category": "integrity",
                    "status": "PASS",
                    "detail": f"Canonical CSV content SHA-256={canonical_hash[:12]}...",
                })
            except Exception as can_exc:
                validation_checks.append({
                    "name": "Canonical Content Fingerprint",
                    "category": "integrity",
                    "status": "FAIL",
                    "detail": f"Failed to canonicalize CSV content: {can_exc}",
                })
                return _fail(
                    "REJECTED",
                    f"CANONICALIZATION_FAILED: {can_exc}",
                    art_fmt=art_u,
                    content_res=content_summary,
                    title_res=title_res_str,
                    period_res=period_res_str,
                )

        # Independent SHA-256 calculation & cross-check
        primary_sha = hashlib.sha256(raw_bytes).hexdigest()
        independent_sha = cls._independent_sha256(raw_bytes)
        hashes_match = bool(primary_sha == independent_sha and is_valid_sha256(primary_sha))
        if not hashes_match:
            validation_checks.append({"name": "Dual SHA-256 Integrity", "category": "integrity", "status": "FAIL", "detail": "Independent SHA-256 recalculation did not match primary digest."})
            return _fail(
                "FAILED",
                "HASH_INTEGRITY_MISMATCH: Independent SHA-256 recalculation did not match primary digest.",
                art_fmt=art_u,
                content_res=content_summary,
                title_res=title_res_str,
                period_res=period_res_str,
            )
        validation_checks.append({
            "name": "Dual SHA-256 Integrity",
            "category": "integrity",
            "status": "PASS",
            "detail": f"Primary and independent SHA-256 match ({primary_sha[:12]}...).",
        })

        return HashIntegrityVerificationResult(
            verification_status="VALIDATED",
            valid=True,
            needs_review=False,
            sha256=primary_sha,
            independent_sha256=independent_sha,
            canonical_content_hash=canonical_hash,
            hashes_match=True,
            file_size=file_size,
            detected_format=art_u,
            content_type=ct_str,
            content_validation_result=content_summary,
            title_matching_result=title_res_str,
            reporting_period_result=period_res_str,
            publication_title=pub_label,
            source_url=source_url,
            acquisition_method=acquisition_method,
            acquired_at=now_iso,
            error=None,
            evidence=evidence_payload,
        )
