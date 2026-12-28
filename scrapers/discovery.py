"""Publication candidate discovery, relevance validation, ranking, and latest edition selection engine.

Provides configuration-driven publication targeting, standardized parsing of reporting periods,
edition/version tags, domain and semantic relevance validation, and hierarchical ranking
to identify the newest publication for any HBS-IS table.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse

from utils.helpers import normalize_to_utc

logger = logging.getLogger(__name__)

_RECENT_VARIANT_WARNINGS: Dict[Tuple[str, str], float] = {}


def _log_variant_not_found_warning(
    publication_variant: str,
    edition_key: str,
    candidate_count: int,
    cand_diagnostics_str: str,
) -> None:
    """Log variant-not-found warning at most once per monitoring attempt (5-second throttle window)."""
    now = time.time()
    key = (str(publication_variant).strip().lower(), str(edition_key).strip().lower())
    last_time = _RECENT_VARIANT_WARNINGS.get(key, 0.0)
    if now - last_time > 5.0:
        _RECENT_VARIANT_WARNINGS[key] = now
        logger.warning(
            "Configured publication_variant '%s' not found for latest edition '%s' (candidates: %d). Candidates inspected: %s",
            publication_variant,
            edition_key,
            candidate_count,
            cand_diagnostics_str,
        )


@dataclass
class PublicationCandidate:
    """Standardized reusable publication candidate representation across scrapers."""

    title: str
    url: str
    display_text: Optional[str] = None
    candidate_display_text: Optional[str] = None
    candidate_href: Optional[str] = None
    resolved_url: Optional[str] = None
    resolved_absolute_url: Optional[str] = None
    document_url: Optional[str] = None
    detail_url: Optional[str] = None
    publication_date: Optional[datetime] = None
    publication_period: Optional[str] = None
    publication_year: Optional[int] = None
    reporting_year: Optional[int] = None
    version: Optional[float] = None
    edition: Optional[str] = None
    volume: Optional[str] = None
    section: Optional[str] = None
    parent_section: Optional[str] = None
    category: Optional[str] = None
    variant: Optional[str] = None
    source_domain: Optional[str] = None
    parent_domain: Optional[str] = None
    source_page_url: Optional[str] = None
    discovery_location: Optional[str] = None
    order_index: int = 0
    content_type: Optional[str] = None
    file_name: Optional[str] = None
    resource_id: Optional[str] = None
    discovery_method: Optional[str] = None
    anchor_attributes: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert candidate to dictionary format for downstream processing."""
        d = asdict(self)
        d["date"] = self.publication_date
        d["period"] = self.publication_period
        d["year"] = self.publication_year
        d["end_year"] = self.reporting_year or self.publication_year
        d["display_text"] = self.display_text or self.candidate_display_text or self.title
        d["candidate_display_text"] = d["display_text"]
        d["candidate_href"] = self.candidate_href
        d["resolved_url"] = self.resolved_url or self.resolved_absolute_url or self.url
        d["resolved_absolute_url"] = d["resolved_url"]
        d["parent_section"] = self.parent_section or self.section
        d["source_page_url"] = self.source_page_url
        d["anchor_attributes"] = self.anchor_attributes or {}
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PublicationCandidate":
        """Construct candidate from loose dictionary."""
        return cls(
            title=str(data.get("title") or "").strip(),
            url=str(data.get("url") or data.get("resolved_url") or data.get("resolved_absolute_url") or "").strip(),
            display_text=data.get("display_text") or data.get("candidate_display_text"),
            candidate_display_text=data.get("candidate_display_text") or data.get("display_text"),
            candidate_href=data.get("candidate_href") or data.get("exact_href") or data.get("raw_href"),
            resolved_url=data.get("resolved_url") or data.get("resolved_absolute_url") or data.get("url"),
            resolved_absolute_url=data.get("resolved_absolute_url") or data.get("resolved_url") or data.get("url"),
            document_url=data.get("document_url"),
            detail_url=data.get("detail_url"),
            publication_date=normalize_to_utc(data.get("publication_date") or data.get("date")),
            publication_period=data.get("publication_period") or data.get("period"),
            publication_year=data.get("publication_year") or data.get("year"),
            reporting_year=data.get("reporting_year") or data.get("end_year"),
            version=data.get("version"),
            edition=data.get("edition"),
            volume=data.get("volume"),
            section=data.get("section") or data.get("parent_section"),
            parent_section=data.get("parent_section") or data.get("section"),
            category=data.get("category"),
            variant=data.get("variant") or data.get("selected_variant"),
            source_domain=data.get("source_domain"),
            parent_domain=data.get("parent_domain"),
            source_page_url=data.get("source_page_url"),
            discovery_location=data.get("discovery_location"),
            order_index=int(data.get("order_index") or 0),
            content_type=data.get("content_type"),
            file_name=data.get("file_name"),
            resource_id=data.get("resource_id"),
            discovery_method=data.get("discovery_method"),
            anchor_attributes=data.get("anchor_attributes"),
        )


# Regular expressions for reporting periods, single years, and version/volume/edition tags
PERIOD_RANGE_PATTERN = re.compile(
    r"\b(?:FY\s*[-–—/]?\s*)?(19\d{2}|20\d{2})\s*[-–—/]\s*(19\d{2}|20\d{2}|\d{2})\b",
    re.IGNORECASE,
)

SHORT_FY_PATTERN = re.compile(
    r"\bFY\s*[-–—/]?\s*(\d{2})\s*[-–—/]\s*(\d{2})\b",
    re.IGNORECASE,
)

SINGLE_YEAR_PATTERN = re.compile(r"\b(19\d{2}|20\d{2})\b")

VERSION_PATTERN = re.compile(
    r"\b(?:Vol(?:ume)?\.?\s*(\d+(?:\.\d+)?)|Edition\s*(\d+(?:\.\d+)?)|Issue\s*(\d+(?:\.\d+)?)|v(\d+(?:\.\d+)?)|(\d{4})\s+(?:Revised\s+)?Edition)\b",
    re.IGNORECASE,
)

VOLUME_PATTERN = re.compile(
    r"\b(Vol(?:ume)?\.?\s*\d+(?:\s*[-–—]\s*[A-Za-z0-9]+|\s+No\.?\s*\d+)?)\b",
    re.IGNORECASE,
)

EDITION_NAME_PATTERN = re.compile(
    r"\b((?:FY\s*)?(?:19\d{2}|20\d{2})\s*[-–—/]\s*(?:19\d{2}|20\d{2}|\d{2})|(?:19\d{2}|20\d{2})\s+(?:Revised\s+)?Edition|Edition\s+(?:19\d{2}|20\d{2}|\d+)|Vol(?:ume)?\.?\s*\d+(?:\s*[-–—]\s*[A-Za-z0-9]+|\s+No\.?\s*\d+)?)\b",
    re.IGNORECASE,
)

KNOWN_MULTI_PART_TLDS: Set[str] = {
    "gov.in", "nic.in", "org.in", "res.in", "ac.in", "co.in", "gen.in",
    "firm.in", "ind.in", "net.in", "edu.in", "mil.in", "co.uk", "org.uk",
    "gov.uk", "com.au", "gov.au", "nic.com", "gov.org",
}

# Known organization identifiers and conflicting markers
ORGANIZATION_CONFLICT_RULES: Dict[str, Dict[str, Set[str]]] = {
    "RBI": {
        "aliases": {"rbi", "reserve bank of india", "reserve bank"},
        "markers": {"wss", "weekly statistical supplement", "rbidocs", "rbi.org.in", "reserve bank"},
    },
    "UDISE": {
        "aliases": {"udise", "udise+", "department of school education", "school education"},
        "markers": {"udise", "udise+", "gross enrolment", "ger", "school education"},
    },
    "CENSUS": {
        "aliases": {"census", "census india", "office of the registrar general", "registrar general", "orgcci"},
        "markers": {"census", "srs", "sample registration system", "abridged life", "srsalt", "birth rate", "death rate", "infant mortality", "maternal mortality"},
    },
    "LABOUR": {
        "aliases": {"labour bureau", "ministry of labour", "labour and employment", "mole"},
        "markers": {"labour", "plfs", "periodic labour force", "unemployment rate", "usual status"},
    },
    "NITI": {
        "aliases": {"niti aayog", "niti"},
        "markers": {"niti", "multidimensional poverty", "mpi", "sustainable development goals", "sdg"},
    },
    "MOSPI": {
        "aliases": {"mospi", "ministry of statistics", "statistics and programme implementation"},
        "markers": {"mospi", "gsdp", "nsdp", "gsva", "national accounts", "state domestic product", "value added"},
    },
    "CBHI": {
        "aliases": {"cbhi", "central bureau of health intelligence", "ministry of health"},
        "markers": {"cbhi", "national health profile", "anaemic", "health infrastructure", "public expenditure on health"},
    },
    "TOURISM": {
        "aliases": {"ministry of tourism", "tourism"},
        "markers": {"tourist", "tourism", "domestic tourist"},
    },
}

# Generic words that should not be used as standalone relevance indicators
STOP_WORDS: Set[str] = {
    "the", "and", "of", "in", "for", "on", "all", "groups", "social",
    "table", "data", "report", "bulletin", "state", "wise", "state-wise",
    "india", "home", "view", "page", "pdf", "html", "doc", "download",
    "number", "statement", "part", "volume", "issue", "edition", "series",
    "statistics", "statistical", "annual", "monthly", "quarterly", "weekly",
    "selected", "general", "overview", "chapter", "release", "press",
}


# Common portal spelling variants normalized symmetrically for matching
_SPELLING_VARIANT_MAP: Dict[str, str] = {
    "multidimentional": "multidimensional",
    "multi-dimentional": "multidimensional",
    "multi dimensional": "multidimensional",
    "multi-dimensional": "multidimensional",
    "foodgarin": "food grain",
    "foodgarins": "food grain",
    "localisation": "localization",
    "organisaton": "organization",
}


def normalize_spelling_variants(text: str) -> str:
    """Normalize common official-portal spelling variants (e.g. 'multidimentional' -> 'multidimensional')."""
    if not text:
        return ""
    out = str(text)
    for variant, canonical in _SPELLING_VARIANT_MAP.items():
        out = re.sub(re.escape(variant), canonical, out, flags=re.IGNORECASE)
    return out


def classify_publication_metadata(
    title: str,
    extracted_text: str = "",
    url: str = "",
    publication_date_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Classify document type, reporting period, publication date, and estimation methodology.

    Distinguishes official survey-based reports (e.g. NFHS-5 2019-21) from discussion papers
    containing extrapolated estimates (e.g. 2022-23 extrapolated from historical reduction rates).
    """
    t_norm = normalize_spelling_variants(title or "")
    txt_norm = normalize_spelling_variants(extracted_text or "")
    url_norm = normalize_spelling_variants(url or "")
    t_low = t_norm.lower()
    txt_low = txt_norm.lower()
    header_blob = f"{t_low} {url_norm.lower()}"

    # Document type classification
    if "discussion paper" in header_blob or re.search(r"\bdiscussion\s+paper\b", txt_low[:1200]):
        doc_type = "DISCUSSION_PAPER"
        doc_type_label = "Discussion Paper"
    elif "working paper" in header_blob or re.search(r"\bworking\s+paper\b", txt_low[:1200]):
        doc_type = "WORKING_PAPER"
        doc_type_label = "Working Paper"
    elif "baseline report" in header_blob:
        doc_type = "BASELINE_REPORT"
        doc_type_label = "Official Report (Baseline)"
    elif "progress review" in header_blob:
        doc_type = "PROGRESS_REVIEW"
        doc_type_label = "Official Report (Progress Review)"
    else:
        doc_type = "OFFICIAL_REPORT"
        doc_type_label = "Official Report"

    # Estimation methodology detection
    extrapolation_patterns = (
        r"\bextrapolat(?:e|ed|ing|ion)\b",
        r"\bhistorical\s+rate\s+of\s+reduction\b",
        r"\bannualized\s+rate\s+of\s+reduction\b",
        r"\brate\s+of\s+decline\b",
        r"\bprojected\s+estimate",
        r"\bcompound(?:ed)?\s+rate\s+of\s+reduction\b",
        r"\breduction\s+rate\b.*\b2022[-–—/]23\b",
    )
    has_extrapolation = any(re.search(pat, txt_low) for pat in extrapolation_patterns)
    survey_match = re.search(r"\bNFHS\s*[-–—]?\s*(\d+)\b", f"{t_norm} {txt_norm}", re.IGNORECASE)
    survey_ref = f"NFHS-{survey_match.group(1)}" if survey_match else None

    if has_extrapolation:
        methodology = "EXTRAPOLATED"
        methodology_note = (
            "Includes extrapolated estimates based on the historical rate of reduction "
            "(not a direct new survey observation)."
        )
    elif survey_ref:
        methodology = "SURVEY_BASED"
        methodology_note = f"Based on {survey_ref} survey data."
    else:
        methodology = "UNKNOWN"
        methodology_note = "Estimation methodology not explicitly detected in document text."

    # Detect data/reporting period (prefer explicit coverage ranges like 2022-23 / 2019-21 / 2015-16)
    data_period: Optional[str] = None
    period_candidates: List[Tuple[int, str]] = []
    for src_text in (t_norm, txt_norm[:4000]):
        for m in re.finditer(r"\b(20\d{2})\s*[-–—/]\s*(\d{2,4})\b", src_text):
            sy = int(m.group(1))
            e_raw = m.group(2)
            ey = int(e_raw) if len(e_raw) == 4 else int(str(sy)[:2] + e_raw)
            if 2005 <= sy <= 2099 and ey == sy + 1:
                label = f"{sy}-{str(ey)[-2:]}"
                period_candidates.append((ey, label))
            elif 2005 <= sy <= 2099 and sy < ey <= sy + 3:
                label = f"{sy}-{str(ey)[-2:]}"
                period_candidates.append((ey, label))
    if period_candidates:
        period_candidates.sort(key=lambda x: x[0], reverse=True)
        data_period = period_candidates[0][1]

    # Detect publication date text (e.g. "January 2024", "July 2023")
    pub_date_label = publication_date_text
    if not pub_date_label:
        m_dt = re.search(
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
            f"{t_norm} {txt_norm[:2000]}",
            re.IGNORECASE,
        )
        if m_dt:
            pub_date_label = f"{m_dt.group(1).title()} {m_dt.group(2)}"
        else:
            m_url_dt = re.search(r"/(20\d{2})-(0[1-9]|1[0-2])/", url_norm)
            if m_url_dt:
                month_names = [
                    "", "January", "February", "March", "April", "May", "June",
                    "July", "August", "September", "October", "November", "December",
                ]
                pub_date_label = f"{month_names[int(m_url_dt.group(2))]} {m_url_dt.group(1)}"

    pub_year: Optional[int] = None
    if pub_date_label:
        m_py = re.search(r"\b(20\d{2})\b", pub_date_label)
        if m_py:
            pub_year = int(m_py.group(1))
    if pub_year is None:
        _, _, py_url = parse_period_and_years(t_norm, url_norm)
        pub_year = py_url

    # Check NITI Aayog attribution
    has_niti_attribution = bool(re.search(r"\bniti\s+aayog\b", f"{t_low} {txt_low} {url_norm.lower()}"))

    return {
        "document_type": doc_type,
        "document_type_label": doc_type_label,
        "estimation_methodology": methodology,
        "is_extrapolated": has_extrapolation,
        "methodology_note": methodology_note,
        "survey_reference": survey_ref,
        "data_period": data_period,
        "publication_date_text": pub_date_label,
        "publication_year": pub_year,
        "has_niti_attribution": has_niti_attribution,
    }


def normalize_title_text(text: str) -> str:
    """Normalize publication title or target for matching across minor formatting differences.

    Handles:
    - Minor differences in punctuation (commas, periods, colons, semicolons, quotes, brackets).
    - Hyphens, en-dashes, em-dashes, underscores, slashes, whitespace.
    - Volume, edition, and issue representations (e.g. 'Vol. 59 No. 1', 'Volume 59-I', 'Vol 59-1').
    - Roman numerals in volume/issue context (I -> 1, II -> 2, III -> 3, IV -> 4, etc.).
    - Unicode whitespace / non-breaking spaces.
    """
    if not text:
        return ""
    # Normalize dashes, hyphens, slashes, underscores to space
    t = normalize_spelling_variants(str(text))
    t = re.sub(r"[\s\-_–—/\\|]+", " ", t.lower())
    # Remove punctuation
    t = re.sub(r"['\",.:;!?()[\]{}#*~`]+", " ", t)
    # Normalize roman numerals in volume/issue/part designations (e.g. 59-I, vol 59 part ii)
    _roman_map = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}
    # Standardize composite volume + issue/number/part (e.g. 'Volume 59-I', 'Vol. 59 No. 1', 'Vol 59 1')
    t = re.sub(
        r"\bvol(?:ume)?\s*(\d+)\s*(?:no\.?|issue|part)?\s*([ivx]+|\d+)\b",
        lambda m: f"vol {m.group(1)} no {_roman_map.get(m.group(2).lower(), m.group(2))}",
        t,
    )
    def _repl_roman(match):
        prefix = match.group(1)
        val = match.group(2).lower()
        num = _roman_map.get(val, val)
        return f"{prefix} {num}"
    t = re.sub(r"\b(vol(?:ume)?|issue|no|part)\s*([ivx]+)\b", _repl_roman, t)
    t = re.sub(r"\b(\d+)\s*([ivx]+)\b", _repl_roman, t)
    # Normalize volume and issue tags
    t = re.sub(r"\bvol(?:ume)?\.?\s*(\d+)", r"vol \1", t)
    t = re.sub(r"\bno\.?\s*(\d+)", r"no \1", t)
    t = re.sub(r"\bissue\s*(\d+)", r"issue \1", t)
    t = re.sub(r"\bpart\s*(\d+)", r"part \1", t)
    # Collapse repeated whitespace
    t = re.sub(r"\s+", " ", t).strip()
    return t


@dataclass
class PublicationMatchResult:
    """Detailed result of intelligent publication family matching."""

    is_match: bool
    confidence_score: float
    match_type: str  # EXACT, FAMILY_EDITION, VARIATION, UNRELATED, CONFLICT, ADMINISTRATIVE
    match_reason: str
    extracted_year: Optional[int] = None
    extracted_period: Optional[str] = None
    extracted_volume: Optional[str] = None
    is_latest: bool = False
    is_historical: bool = False
    matched_terms: List[str] = field(default_factory=list)
    missing_terms: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def is_latest_target(publication_target: Optional[str]) -> bool:
    """Return True when publication_target is 'latest' or 'latest_available' (case-insensitive)."""
    if not isinstance(publication_target, str):
        return False
    return publication_target.strip().lower() in ("latest", "latest_available")


class PublicationFamilyMatcher:
    """Intelligent publication-family relevance matching and edition selection engine.

    Enforces:
    - Normalization of punctuation, dashes, casing, whitespace, and abbreviations (e.g. SRS <-> Sample Registration System).
    - Separation of core distinguishing keywords from generic words ("India", "population", "statistics", "report", "Census", "data", "figures").
    - Strict rejection of unrelated publications even if generic words are shared.
    - Identification and rejection of administrative notices, procurement RFPs, and tenders.
    - Extraction of publication year, reporting period, and volume.
    - Deterministic selection of the newest valid edition among matching editions.
    """

    GENERIC_WORDS: Set[str] = {
        "india", "population", "statistics", "statistical", "report", "reports",
        "census", "data", "figure", "figures", "basic", "national", "state", "states",
        "district", "districts", "sub-district", "table", "tables", "total", "provisional",
        "final", "government", "ministry", "department", "download", "view", "pdf",
        "excel", "file", "page", "annual", "monthly", "quarterly", "weekly", "release",
        "overview", "series", "supplement", "indicator", "indicators", "summary",
        "compendium", "abstract", "of", "the", "and", "for", "in", "on", "to", "by", "at",
    }

    ADMIN_TERMS: Set[str] = {
        "tender", "tenders", "rfp", "procurement", "bid", "bids", "bidders",
        "corrigendum", "clarification regarding", "technical evaluation", "quotation",
        "supply of", "disposal of", "pulping of", "photocopying of", "hiring of",
        "engagement of", "manpower under", "notice no", "e-tendering",
        # Recruitment, HR, and exam notices must never match statistical publications
        "document verification", "post code", "ssc selection post", "selection post",
        "recruitment", "vacancy", "vacancies", "admit card", "interview schedule",
        "shortlisted candidate", "shortlisted candidates", "seniority list",
        "transfer order", "appointment letter", "notice regarding",
    }

    NON_DATASET_NAV_TERMS: Set[str] = {
        "glossary", "faq", "faqs", "frequently asked questions",
        "login", "sign in", "signin", "sign up", "signup", "register",
        "privacy policy", "terms of use", "terms and conditions",
        "contact us", "about us", "sitemap", "site map",
        "press release", "press-release", "press note",
        "feedback", "disclaimer", "cookie policy", "accessibility statement",
    }

    ACRONYM_MAP: Dict[str, str] = {
        "indian": "india",
        "srs": "sample registration system",
        "cpi": "consumer price index",
        "wpi": "wholesale price index",
        "iip": "index of industrial production",
        "gdp": "gross domestic product",
        "gva": "gross value added",
        "nva": "net value added",
        "gsva": "gross state value added",
        "nsva": "net state value added",
        "gsdp": "gross state domestic product",
        "nsdp": "net state domestic product",
        "plfs": "periodic labour force survey",
        "ger": "gross enrolment ratio",
        "udise": "unified district information system for education",
        "crb": "cause of death",
        "cod": "cause of death",
        "mmr": "maternal mortality ratio",
        "imr": "infant mortality rate",
        "tfr": "total fertility rate",
        "nhp": "national health profile",
        "mpi": "multidimensional poverty index",
        "isfr": "india state of forest report",
        "dot": "department of telecommunications",
        "morth": "ministry of road transport and highways",
        "cea": "central electricity authority",
        "mospi": "ministry of statistics and programme implementation",
        "dfpd": "department of food and public distribution",
        "sfr": "state of forest report",
        "scb": "scheduled commercial bank",
        "scbs": "scheduled commercial banks",
        "rrb": "regional rural bank",
        "rrbs": "regional rural banks",
        "psb": "public sector bank",
        "psbs": "public sector banks",
        "pvtb": "private sector bank",
        "pvtbs": "private sector banks",
        "ucb": "urban cooperative bank",
        "ucbs": "urban cooperative banks",
        "nbfc": "non banking financial company",
        "nbfcs": "non banking financial companies",
        "bsr": "basic statistical return",
        "msme": "micro small medium enterprise",
        "msmes": "micro small medium enterprises",
        "npa": "non performing asset",
        "npas": "non performing assets",
        "rbi": "reserve bank of india",
        "foodgrain": "food grain",
        "foodgrains": "food grain",
        "foodgarin": "food grain",
        "foodgarins": "food grain",
    }

    _PERIOD_TOKENS: Set[str] = {
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november", "december",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
        "q1", "q2", "q3", "q4", "fy", "quarter", "ended", "ending",
    }

    @classmethod
    def match_candidate(
        cls,
        target_publication: str,
        candidate_title: str,
        candidate_url: str = "",
        *,
        organization: Optional[str] = None,
        listing_title: Optional[str] = None,
        link_text: Optional[str] = None,
        section: Optional[str] = None,
        parent_page: Optional[str] = None,
        pdf_title: Optional[str] = None,
        extracted_text: Optional[str] = None,
        allow_multilingual_fallback: bool = False,
        publication_keywords: Optional[str] = None,
    ) -> PublicationMatchResult:
        """Evaluate candidate publication against requested target publication family."""
        target_raw = normalize_spelling_variants((target_publication or "").strip())
        # Separate title/metadata context from body extracted_text so auxiliary-document
        # guards (e.g. 'methodology', 'glossary', 'faq') inspect ONLY title/metadata/URL,
        # never body text mentioning e.g. 'Alkire-Foster methodology' inside a real report.
        title_meta_parts = [
            candidate_title or "",
            listing_title or "",
            link_text or "",
            pdf_title or "",
            section or "",
        ]
        title_meta_raw = normalize_spelling_variants(
            " ".join(p.strip() for p in title_meta_parts if p and p.strip())
        )
        extracted_sample_norm = normalize_spelling_variants(
            (extracted_text or "")[:600].strip()
        )
        cand_raw = " ".join(p for p in (title_meta_raw, extracted_sample_norm) if p).strip()

        if not target_raw or not cand_raw:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.0,
                match_type="UNRELATED",
                match_reason="Empty target publication or candidate title.",
            )

        title_meta_lower = title_meta_raw.lower()
        cand_lower = cand_raw.lower()
        target_lower = target_raw.lower()
        candidate_url_norm = normalize_spelling_variants(candidate_url or "")
        combined_cand = f"{title_meta_lower} {candidate_url_norm.lower()}"

        # 1. Administrative or procurement tender rejection
        norm_combined = re.sub(r"[\-_/.:?&=]", " ", combined_cand)
        for term in cls.ADMIN_TERMS:
            if re.search(r"\b" + re.escape(term) + r"\b", norm_combined):
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.0,
                    match_type="ADMINISTRATIVE",
                    match_reason=f"Rejected: Administrative or tender document ('{term}'), not a publication.",
                )

        # 1b. Language mismatch rejection (Reject Hindi-only / unrelated Devanagari candidates if target is English,
        # while allowing legitimate bilingual publications or generic Devanagari action labels like 'देखें'
        # whose URL/English text genuinely matches the target).
        cand_has_devanagari = bool(re.search(r"[\u0900-\u097F]", cand_raw))
        target_has_devanagari = bool(re.search(r"[\u0900-\u097F]", target_raw))
        if cand_has_devanagari and not target_has_devanagari:
            ascii_part = re.sub(r"[\u0900-\u097F]+", " ", cand_raw)
            ascii_clean = re.sub(r"[()\[\]\-–—/\\,.:;!?\"']+", " ", ascii_part.lower())
            ascii_clean = re.sub(r"\s+", " ", ascii_clean).strip()
            url_clean_lang = re.sub(r"[()\[\]\-–—/\\,.:;!?\"'_]+", " ", (candidate_url or "").lower())
            url_clean_lang = re.sub(r"\s+", " ", url_clean_lang).strip()
            t_clean_lang = re.sub(r"[()\[\]\-–—/\\,.:;!?\"']+", " ", target_lower)
            t_clean_lang = re.sub(r"\s+", " ", t_clean_lang).strip()
            t_core_lang = [w for w in t_clean_lang.split() if w not in cls.GENERIC_WORDS and len(w) > 1]
            ascii_tokens = set(ascii_clean.split())
            url_tokens = set(url_clean_lang.split())
            bilingual_match = bool(
                ascii_clean
                and (
                    t_clean_lang in ascii_clean
                    or (t_core_lang and all(w in ascii_tokens for w in t_core_lang))
                )
            )
            url_english_match = bool(
                is_generic_download_label(cand_raw)
                and url_clean_lang
                and "hindi" not in url_tokens
                and (
                    t_clean_lang in url_clean_lang
                    or (t_core_lang and all(w in url_tokens for w in t_core_lang))
                    or "english" in url_tokens
                )
            )
            if not bilingual_match and not url_english_match:
                if allow_multilingual_fallback:
                    from scrapers.language_resolver import score_multilingual_match
                    ml_ok, ml_score, ml_reason = score_multilingual_match(
                        target_raw,
                        title_meta_raw or cand_raw,
                        candidate_url,
                        publication_keywords=publication_keywords,
                    )
                    if ml_ok:
                        ext_period, _, ext_ey = parse_period_and_years(cand_raw, candidate_url)
                        return PublicationMatchResult(
                            is_match=True,
                            confidence_score=ml_score,
                            match_type="MULTILINGUAL_MATCH",
                            match_reason=ml_reason,
                            extracted_year=ext_ey,
                            extracted_period=ext_period,
                        )
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.0,
                    match_type="LANGUAGE_MISMATCH",
                    match_reason="Rejected: Hindi-language publication does not match expected English publication target.",
                )

        # 1c. Reserved keyword 'latest': accept any valid downloadable publication/dataset
        # (after rejecting administrative/tender and navigation/glossary/FAQ/login/press-release links).
        if is_latest_target(target_raw):
            for nav_term in cls.NON_DATASET_NAV_TERMS:
                if re.search(r"\b" + re.escape(nav_term) + r"\b", norm_combined):
                    return PublicationMatchResult(
                        is_match=False,
                        confidence_score=0.0,
                        match_type="NON_DATASET_LINK",
                        match_reason=f"Rejected: Navigation or non-dataset link ('{nav_term}') in latest mode.",
                    )
            ext_period, _, ext_ey = parse_period_and_years(cand_raw, candidate_url)
            return PublicationMatchResult(
                is_match=True,
                confidence_score=0.85,
                match_type="LATEST_MODE",
                match_reason="Matched under reserved 'latest' target mode.",
                extracted_year=ext_ey,
                extracted_period=ext_period,
            )

        # 2. Topic conflict checks (e.g. maternal mortality, infant mortality, life tables when target did not request it)
        if "maternal" in combined_cand and "maternal" not in target_lower:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.30,
                match_type="CONFLICT",
                match_reason="Rejected: Specialized topic bulletin ('maternal mortality') does not match general publication target.",
            )
        if ("infant" in combined_cand or "imr" in combined_cand) and ("infant" not in target_lower and "imr" not in target_lower):
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.30,
                match_type="CONFLICT",
                match_reason="Rejected: Specialized topic bulletin ('infant mortality') does not match general publication target.",
            )

        target_has_life_tables = any(w in target_lower for w in ("life table", "life tables", "abridged", "expectation of life", "srsalt"))
        cand_has_life_tables = any(w in cand_lower for w in ("life table", "life tables", "abridged", "expectation of life", "srsalt"))
        if target_has_life_tables and not cand_has_life_tables:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.20,
                match_type="CONFLICT",
                match_reason="Rejected: Candidate does not match Abridged Life Tables target.",
            )
        if not target_has_life_tables and cand_has_life_tables:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.20,
                match_type="CONFLICT",
                match_reason="Rejected: Life tables candidate does not match general publication target.",
            )

        # 2b. Periodicity & geographic-granularity conflict guards
        _sub_annual_freq = ("monthly", "quarterly", "weekly", "daily")
        _month_names = (
            "january", "february", "march", "april", "june", "july",
            "august", "september", "october", "november", "december",
        )
        _month_abbrevs = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"}
        url_fname_words = set(re.split(r"[\s\-_/.:]+", os.path.basename(urlparse(candidate_url).path.lower()) if candidate_url else ""))
        cand_word_set = set(re.split(r"[\s\-_/.:]+", cand_lower))
        target_word_set = set(re.split(r"[\s\-_/.:]+", target_lower))
        # Strip issue/publish date phrases before checking month names in title
        cand_no_issue_date = re.sub(r"\b(?:issued|published|released|dated)\s+(?:on\s+)?(?:\d{1,2}\s+)?[a-z]+\s+\d{4}\b", "", cand_lower)
        if "annual" in target_word_set and not any(m in target_word_set for m in _sub_annual_freq + _month_names) and not (target_word_set & _month_abbrevs):
            if (
                any(p in cand_lower for p in _sub_annual_freq)
                or any(m in cand_no_issue_date for m in _month_names)
                or bool(url_fname_words & _month_abbrevs)
            ):
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.20,
                    match_type="CONFLICT",
                    match_reason="Rejected: Sub-annual/monthly edition does not match annual target.",
                )
            if "bulletin" in cand_word_set and "bulletin" not in target_word_set:
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.20,
                    match_type="CONFLICT",
                    match_reason="Rejected: Periodic bulletin does not match annual summary target.",
                )
        if (
            any(sw in cand_lower for sw in ("state-wise", "statewise", "state wise"))
            and any(nat in target_lower for nat in ("all india", "all-india", "national"))
            and not any(sw in target_lower for sw in ("state-wise", "statewise", "state wise"))
        ):
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.20,
                match_type="CONFLICT",
                match_reason="Rejected: State-wise statement does not match national-level target.",
            )

        # 2b-ii. Mutually exclusive statistical qualifier conflict guard
        # Prevents accepting opposite series (e.g., "Net Value Added" for "Gross Value Added",
        # "Constant Prices" for "Current Prices", "Rural" for "Urban") via partial token overlap.
        _t_qtokens = set(re.findall(r"[a-z0-9]+", target_lower))
        _c_qtokens = set(re.findall(r"[a-z0-9]+", cand_lower))
        _exclusive_pairs = (
            ({"gross", "gva", "gdp", "gsva", "gfd"}, {"net", "nva", "ndp", "nsva", "nfd"}, False),
            ({"nominal"}, {"real"}, False),
            ({"constant"}, {"current"}, True),  # only when price/prices context is present
            ({"rural"}, {"urban"}, False),
            ({"export", "exports"}, {"import", "imports"}, False),
            ({"direct"}, {"indirect"}, False),
            ({"domestic"}, {"external"}, False),
            ({"asset", "assets"}, {"liability", "liabilities"}, False),
            ({"wholesale", "wpi"}, {"consumer", "retail", "cpi"}, False),
        )
        for _side_a, _side_b, _needs_price_ctx in _exclusive_pairs:
            if _needs_price_ctx and not ({"price", "prices"} & (_t_qtokens | _c_qtokens)):
                continue
            _t_has_a = bool(_t_qtokens & _side_a)
            _t_has_b = bool(_t_qtokens & _side_b)
            _c_has_a = bool(_c_qtokens & _side_a)
            _c_has_b = bool(_c_qtokens & _side_b)
            # Only reject when target specifies strictly one side AND candidate specifies strictly the opposite side
            # (combined publications like "GSVA/NSVA" or "Rural and Urban" contain both and are allowed).
            if (_t_has_a and not _t_has_b and _c_has_b and not _c_has_a) or (
                _t_has_b and not _t_has_a and _c_has_a and not _c_has_b
            ):
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.0,
                    match_type="CONFLICT",
                    match_reason=(
                        f"Rejected: Mutually exclusive statistical qualifier conflict between target "
                        f"'{target_raw}' and candidate '{cand_raw}'."
                    ),
                )

        # 2c. Companion / auxiliary / calendar / metadata / notice document guards
        # Context-aware phrases: never reject bare "annual" because main publications are annual reports.
        _companion_markers = (
            "annual release calendar",
            "release calendar",
            "publication calendar",
            "calendar of the dataset",
            "publication schedule",
            "release schedule",
            "national metadata structure",
            "nmds",
            "metadata for",
            "methodology",
            "methodological",
            "user guide",
            "instruction manual",
            "concepts and definitions",
            "explanatory notes",
            "forwarding letter",
            "press release",
            "press note",
            "public notice",
            "announcement",
            "office memorandum",
            "glossary",
            "frequently asked question",
            "frequently asked questions",
            "faq",
            "explainer",
            "strategy for",
            "corrigendum",
            "errata",
        )
        _url_path_norm = re.sub(r"[\-_/.:?&=]+", " ", candidate_url_norm.lower())
        for _cm in _companion_markers:
            if (_cm in title_meta_lower or _cm in _url_path_norm) and _cm not in target_lower:
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.15,
                    match_type="CONFLICT",
                    match_reason=f"Rejected: Companion/calendar/auxiliary document ('{_cm}') does not match main publication target.",
                )

        if not target_has_devanagari and "hindi" not in target_lower and "bilingual" not in target_lower:
            if (
                "(hindi)" in cand_lower
                or re.search(r"(?:^|[_\-/])hindi(?:$|[_\-/.])", (candidate_url or "").lower())
                or re.search(r"(?:^|[_\-/])hi(?:$|[_\-/.])", os.path.basename(urlparse(candidate_url or "").path.lower()))
            ) and "english" not in cand_lower:
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.10,
                    match_type="LANGUAGE_MISMATCH",
                    match_reason="Rejected: Hindi-language attachment does not match expected English publication target.",
                )

        target_is_vol1 = bool(re.search(r"\bvol(?:ume)?\.?\s*(?:1|i)\b", target_lower))
        cand_is_vol1 = bool(re.search(r"\bvol(?:ume)?\.?\s*(?:1|i)\b", cand_lower))
        cand_is_vol2 = bool(re.search(r"\bvol(?:ume)?\.?\s*(?:2|ii)\b", cand_lower))
        if target_is_vol1:
            if cand_is_vol2:
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.15,
                    match_type="CONFLICT",
                    match_reason="Rejected: Volume II does not match Volume I target.",
                )
            for _non_vol1 in ("summary results", "factsheet", "press release", "press note", "instruction manual", "schedule"):
                if _non_vol1 in cand_lower and _non_vol1 not in target_lower:
                    return PublicationMatchResult(
                        is_match=False,
                        confidence_score=0.15,
                        match_type="CONFLICT",
                        match_reason=f"Rejected: '{_non_vol1}' does not match Volume I target.",
                    )
        if "summary results" in target_lower and cand_is_vol1 and not cand_is_vol2:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.15,
                match_type="CONFLICT",
                match_reason="Rejected: Volume I does not match Summary Results target.",
            )
        if "environment accounts" in title_meta_lower and "environment accounts" not in target_lower:
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.20,
                match_type="CONFLICT",
                match_reason="Rejected: 'Environment Accounts' is a distinct series from 'Environment Statistics'.",
            )
        if ("vol ii" in cand_lower or "vol. ii" in cand_lower or "vol 2" in cand_lower or "vol. 2" in cand_lower) and not any(
            v in target_lower for v in ("vol ii", "vol. ii", "vol 2", "vol. 2", "volume ii", "volume 2")
        ):
            return PublicationMatchResult(
                is_match=False,
                confidence_score=0.20,
                match_type="CONFLICT",
                match_reason="Rejected: Volume II publication does not match primary Volume I / main publication target.",
            )

        # 2d. Explicit table-number conflict guard (e.g., Table 2.3 must not match Table 2.1 or Table 2.13)
        _tbl_num_re = re.compile(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b|\b(\d+\.\d+)\b", re.IGNORECASE)
        _t_nums = [m.group(1) or m.group(2) for m in _tbl_num_re.finditer(target_raw)]
        if _t_nums:
            _c_nums = [m.group(1) or m.group(2) for m in _tbl_num_re.finditer(f"{cand_raw} {candidate_url or ''}")]
            if _c_nums and not any(tn in _c_nums for tn in _t_nums):
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.10,
                    match_type="CONFLICT",
                    match_reason=f"Rejected: Candidate table number ({', '.join(_c_nums)}) does not match target table number ({', '.join(_t_nums)}).",
                )

        def clean_text(s: str) -> str:
            # Strip trailing document file extensions before normalizing tokens
            s = re.sub(r"\.(?:xlsx|xls|xlsm|pdf|csv|zip|doc|docx)\b", " ", s, flags=re.IGNORECASE)
            # Normalize possessives like SCB's -> scb
            s = re.sub(r"'s\b", "", s, flags=re.IGNORECASE)
            s = re.sub(r"[()\[\]\-–—_/\\,.:;!?\"']+", " ", s.lower())
            return re.sub(r"\s+", " ", s).strip()

        c_clean = clean_text(cand_raw)
        t_clean = clean_text(target_raw)

        # Extract year and volume for candidate and target
        t_period, t_sy, t_ey = parse_period_and_years(target_raw)
        t_eff_year = t_ey or t_sy
        period, sy, ey = parse_period_and_years(cand_raw, candidate_url)
        eff_year = ey or sy
        ed_str, ver_float, vol_str = extract_edition_and_version(cand_raw, candidate_url)

        def _apply_period_check(base_score: float, reason: str, m_type: str) -> PublicationMatchResult:
            score = base_score
            final_reason = reason
            final_type = m_type
            if t_eff_year and eff_year and int(t_eff_year) != int(eff_year):
                score = max(0.25, score - 0.35)
                final_type = "PERIOD_MISMATCH"
                final_reason = f"{reason} (Reporting period mismatch: expected {t_period or t_eff_year}, found {period or eff_year})."
            elif t_period and period:
                t_months = {m for m in cls._PERIOD_TOKENS if m in t_period.lower()}
                c_months = {m for m in cls._PERIOD_TOKENS if m in period.lower()}
                if t_months and c_months and not t_months.intersection(c_months):
                    score = max(0.30, score - 0.30)
                    final_type = "PERIOD_MISMATCH"
                    final_reason = f"{reason} (Reporting month mismatch: expected {t_period}, found {period})."
                elif t_eff_year == eff_year:
                    score = min(1.0, score + 0.04)
            elif t_eff_year and eff_year and int(t_eff_year) == int(eff_year):
                score = min(1.0, score + 0.03)
            if _t_nums and any(tn in _c_nums for tn in _t_nums) if (_t_nums and '_c_nums' in locals() and _c_nums) else False:
                score = min(1.0, score + 0.04)
            return PublicationMatchResult(
                is_match=True,
                confidence_score=score,
                match_type=final_type,
                match_reason=final_reason,
                extracted_year=eff_year,
                extracted_period=period,
                extracted_volume=vol_str,
            )

        # 3. Exact normalized match or direct series edition match
        # E.g. "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I" starts with target
        if t_clean in c_clean or c_clean.startswith(t_clean):
            vol_note = f" ({vol_str})" if vol_str else ""
            yr_note = f" {eff_year}" if eff_year else ""
            return PublicationMatchResult(
                is_match=True,
                confidence_score=1.0,
                match_type="FAMILY_EDITION",
                match_reason=f"Exact publication family edition match{yr_note}{vol_note}.",
                extracted_year=eff_year,
                extracted_period=period,
                extracted_volume=vol_str,
            )

        # 3b. Publication-family check for National Multidimensional Poverty Index (MPI)
        # Allows exact National MPI reports (strongest match) and closely related MPI discussion
        # papers while rejecting generic poverty reports or unrelated SDG publications.
        target_is_mpi = (
            ("multidimensional" in target_lower and "poverty" in target_lower)
            or bool(re.search(r"\bmpi\b", target_lower))
        )
        if target_is_mpi:
            # Evaluate title/metadata independently of URL filename so a candidate is NEVER
            # selected solely because its URL or filename contains 'MPI'.
            title_clean_mpi = clean_text(title_meta_raw) if title_meta_raw else c_clean
            title_has_multidim = "multidimensional" in title_clean_mpi
            title_has_poverty = "poverty" in title_clean_mpi
            title_has_mpi_acro = bool(re.search(r"\bmpi\b", title_clean_mpi))
            cand_has_multidim = "multidimensional" in c_clean
            cand_has_poverty = "poverty" in c_clean
            if not (title_has_multidim and title_has_poverty) and not title_has_mpi_acro:
                # Reject generic poverty reports and URL-only 'mpi' filename matches
                if not (cand_has_multidim and cand_has_poverty and extracted_sample_norm):
                    return PublicationMatchResult(
                        is_match=False,
                        confidence_score=0.0,
                        match_type="UNRELATED",
                        match_reason="Rejected: Candidate title/content does not identify a Multidimensional Poverty Index (MPI) publication (URL-only or generic poverty match rejected).",
                    )
            is_discussion_paper = "discussion paper" in c_clean or "working paper" in c_clean
            if is_discussion_paper or (cand_has_multidim and cand_has_poverty) or title_has_mpi_acro:
                return PublicationMatchResult(
                    is_match=True,
                    confidence_score=0.90 if is_discussion_paper else 0.93,
                    match_type="RELATED_PUBLICATION" if is_discussion_paper else "FAMILY_EDITION",
                    match_reason=(
                        "Matched related Multidimensional Poverty Index (MPI) discussion paper."
                        if is_discussion_paper
                        else "Matched Multidimensional Poverty Index (MPI) publication family."
                    ),
                    extracted_year=eff_year,
                    extracted_period=period,
                    extracted_volume=vol_str,
                    matched_terms=["multidimensional", "poverty"],
                )

        # 4. Acronym and Title Variation Expansion
        expanded_target_variants = [t_clean]
        for acr, phrase in cls.ACRONYM_MAP.items():
            if acr in t_clean.split():
                expanded_target_variants.append(t_clean.replace(acr, phrase))
            if phrase in t_clean:
                expanded_target_variants.append(t_clean.replace(phrase, acr))

        for var in expanded_target_variants:
            if var in c_clean or c_clean in var or c_clean.startswith(var):
                return PublicationMatchResult(
                    is_match=True,
                    confidence_score=0.95,
                    match_type="VARIATION",
                    match_reason="Legitimate acronym/title variation match for target publication family.",
                    extracted_year=eff_year,
                    extracted_period=period,
                    extracted_volume=vol_str,
                )

        # 4b. Generic initialism/acronym expansion match (e.g. "HDI" <-> "Health Dynamics of India")
        target_alpha_tokens = [w for w in t_clean.split() if w.isalpha() and len(w) >= 3]
        if len(target_alpha_tokens) == 1 and len(t_clean.split()) <= 2:
            acr = target_alpha_tokens[0]
            connectors = {"of", "and", "in", "for", "on", "the", "to", "at", "by", "with", "from"}
            cand_alpha_words = [w for w in c_clean.split() if w.isalpha()]
            cand_content_words = [w for w in cand_alpha_words if w not in connectors]
            all_initials = "".join(w[0] for w in cand_alpha_words)
            content_initials = "".join(w[0] for w in cand_content_words)
            if acr in all_initials or acr in content_initials:
                return PublicationMatchResult(
                    is_match=True,
                    confidence_score=0.92,
                    match_type="VARIATION",
                    match_reason=f"Matched publication acronym '{acr.upper()}' against full title.",
                    extracted_year=eff_year,
                    extracted_period=period,
                    extracted_volume=vol_str,
                )

        # 5. Concept & keyword analysis
        # Exclude period/year tokens when comparing core publication family words so
        # filenames omitting a date/month (e.g. "... of SCBs.xlsx" vs "... MARCH 2026") still match.
        def _is_period_or_year(tok: str) -> bool:
            if tok in cls._PERIOD_TOKENS:
                return True
            if tok.isdigit() and len(tok) == 4 and 1900 <= int(tok) <= 2099:
                return True
            return False

        t_tokens = [
            w for w in t_clean.split()
            if w not in cls.GENERIC_WORDS and not _is_period_or_year(w) and len(w) > 1
        ]
        c_tokens = [
            w for w in c_clean.split()
            if w not in cls.GENERIC_WORDS and not _is_period_or_year(w) and len(w) > 1
        ]
        if len(t_tokens) <= 1:
            _series_words = {"annual", "monthly", "quarterly", "summary", "bulletin", "statement", "outlook", "report"}
            t_tokens = [w for w in t_clean.split() if (w not in cls.GENERIC_WORDS or w in _series_words) and not _is_period_or_year(w) and len(w) > 1]
            c_tokens = [w for w in c_clean.split() if (w not in cls.GENERIC_WORDS or w in _series_words) and not _is_period_or_year(w) and len(w) > 1]

        def expand_tokens(tokens: List[str]) -> Set[str]:
            res = set(tokens)
            for tk in tokens:
                if tk in cls.ACRONYM_MAP:
                    res.update(cls.ACRONYM_MAP[tk].split())
            if {"annual", "survey", "industries"}.issubset(res):
                res.add("asi")
            if "asi" in res:
                res.update({"annual", "survey", "industries"})
            if {"scheduled", "commercial", "bank"}.issubset(res) or {"scheduled", "commercial", "banks"}.issubset(res):
                res.update({"scb", "scbs", "scheduled", "commercial", "bank", "banks"})
            if {"regional", "rural", "bank"}.issubset(res) or {"regional", "rural", "banks"}.issubset(res):
                res.update({"rrb", "rrbs", "regional", "rural", "bank", "banks"})
            if {"public", "sector", "bank"}.issubset(res) or {"public", "sector", "banks"}.issubset(res):
                res.update({"psb", "psbs", "public", "sector", "bank", "banks"})
            if {"urban", "cooperative", "bank"}.issubset(res) or {"urban", "cooperative", "banks"}.issubset(res):
                res.update({"ucb", "ucbs", "urban", "cooperative", "bank", "banks"})
            if {"department", "telecommunications"}.issubset(res) or "dot" in res:
                res.update({"dot", "department", "telecommunications"})
            return res

        t_expanded = expand_tokens(t_tokens)
        c_expanded = expand_tokens(c_tokens)
        if candidate_url:
            _url_base = os.path.splitext(os.path.basename(urlparse(candidate_url).path))[0]
            if _url_base:
                _url_tokens = [w for w in clean_text(_url_base).split() if w not in cls.GENERIC_WORDS and len(w) > 1]
                c_expanded.update(expand_tokens(_url_tokens))
        if re.search(r"\bannual\s+survey\s+of\s+industries\b", t_clean) or "asi" in t_expanded:
            t_expanded.add("asi")
            t_expanded.add("industries")
        if re.search(r"\bannual\s+survey\s+of\s+industries\b", c_clean) or "asi" in c_expanded:
            c_expanded.add("asi")
            c_expanded.add("industries")

        # Special check for SRS publication family
        target_has_srs = bool({"srs", "sample", "registration", "system"}.intersection(t_expanded))
        cand_has_srs = bool({"srs", "sample", "registration", "system"}.intersection(c_expanded))
        target_has_bulletin = "bulletin" in target_lower
        cand_has_bulletin = "bulletin" in cand_lower or "statistical report" in cand_lower or "report" in cand_lower

        if target_has_srs:
            if not cand_has_srs:
                return PublicationMatchResult(
                    is_match=False,
                    confidence_score=0.0,
                    match_type="UNRELATED",
                    match_reason="Rejected: Candidate does not contain target publication family ('srs', 'sample registration system').",
                )
            if target_has_bulletin and cand_has_bulletin:
                return PublicationMatchResult(
                    is_match=True,
                    confidence_score=0.92,
                    match_type="VARIATION",
                    match_reason="Matched publication family and bulletin series.",
                    extracted_year=eff_year,
                    extracted_period=period,
                    extracted_volume=vol_str,
                )
            if cand_has_srs:
                return PublicationMatchResult(
                    is_match=True,
                    confidence_score=0.85,
                    match_type="FAMILY_EDITION",
                    match_reason="Matched core SRS publication family.",
                    extracted_year=eff_year,
                    extracted_period=period,
                    extracted_volume=vol_str,
                )

        # General non-SRS overlap with weighted distinctive subject terms & synonyms
        _synonym_groups = (
            {"power", "electricity", "energy"},
            {"availability", "available", "supply"},
            {"loss", "losses"},
            {"road", "roads"},
            {"highway", "highways"},
            {"deposit", "deposits"},
            {"loan", "loans"},
            {"branch", "branches", "office", "offices"},
            {"worker", "workers", "labourer", "labourers", "laborer", "laborers"},
            {"export", "exports"},
            {"import", "imports"},
            {"price", "prices"},
            {"requirement", "demand"},
            {"installed", "generation"},
        )
        _syn_lookup: Dict[str, Set[str]] = {}
        for _grp in _synonym_groups:
            for _w in _grp:
                _syn_lookup[_w] = _grp

        def _expand_with_synonyms(tokens_set: Set[str]) -> Set[str]:
            out = set(tokens_set)
            for tk in tokens_set:
                if tk in _syn_lookup:
                    out.update(_syn_lookup[tk])
                if len(tk) > 4 and tk.endswith("s"):
                    out.add(tk[:-1])
                elif len(tk) > 3 and not tk.endswith("s"):
                    out.add(tk + "s")
            return out

        c_sem = _expand_with_synonyms(c_expanded)
        _secondary_qualifiers = {
            "wise", "state", "statewise", "per", "capita", "actual", "position",
            "terms", "vis", "all", "india", "total", "number", "status", "summary",
            "general", "review", "report", "data", "statistics", "statistical",
            "table", "tables", "bulletin", "annual", "monthly", "quarterly",
            "weekly", "year", "book", "handbook", "series", "release", "edition",
            "latest", "sector", "sectorwise", "bank", "bankwise", "country",
            "region", "category", "group", "revised", "estimates", "estimate",
            "provisional", "final", "actuals", "budget", "budgets",
        }
        _t_no_paren_all = clean_text(re.sub(r"\([^)]*\)", " ", target_raw))
        _t_distinctive = [
            w for w in _t_no_paren_all.split()
            if w not in cls.GENERIC_WORDS
            and w not in _secondary_qualifiers
            and not _is_period_or_year(w)
            and not w.isdigit()
            and len(w) >= 3
        ]
        _t_distinctive_set = set(_t_distinctive)

        matched_distinctive = sorted(w for w in _t_distinctive_set if (w in c_sem or (_syn_lookup.get(w, set()) & c_sem)))
        missing_distinctive = sorted(w for w in _t_distinctive_set if w not in matched_distinctive)

        overlap = t_expanded.intersection(c_sem)
        all_matched = sorted(overlap)
        all_missing = sorted(t_expanded - overlap)

        if t_expanded and len(overlap) == len(t_expanded):
            res_ok = _apply_period_check(0.92, "Matched all core publication family tokens.", "VARIATION")
            res_ok.matched_terms = all_matched
            res_ok.missing_terms = []
            return res_ok
        elif t_expanded and len(t_expanded) >= 4 and len(overlap) >= 3 and (len(overlap) / len(t_expanded)) >= 0.75:
            res_ok = _apply_period_check(0.86, "Strong semantic overlap with core publication family keywords.", "VARIATION")
            res_ok.matched_terms = all_matched
            res_ok.missing_terms = all_missing
            return res_ok

        # 5b. Distinctive subject-term matching (e.g. "State-wise Per Capita Availability of Power"
        # vs "State-wise Power Availability Report" -> {"availability", "power"} match 100%)
        if _t_distinctive_set:
            distinctive_cov = len(matched_distinctive) / len(_t_distinctive_set)
            # Check for strong subject bigram in candidate
            t_bigrams = {
                f"{_t_distinctive[i]} {_t_distinctive[i + 1]}"
                for i in range(len(_t_distinctive) - 1)
            }
            c_clean_words = c_clean.split()
            c_bigrams = {
                f"{c_clean_words[i]} {c_clean_words[i + 1]}"
                for i in range(len(c_clean_words) - 1)
            }
            has_subject_bigram = bool(t_bigrams & c_bigrams)
            min_required = 1 if len(_t_distinctive_set) == 1 else 2
            # For short targets (<= 3 distinctive subject terms), require all distinctive
            # terms to match so partial 2/3 keyword overlap cannot accept a different series.
            short_target_ok = len(_t_distinctive_set) > 3 or len(matched_distinctive) == len(_t_distinctive_set)

            if short_target_ok and len(matched_distinctive) >= min_required and (
                distinctive_cov >= 0.60 or (has_subject_bigram and distinctive_cov >= 0.50)
            ):
                base_sc = min(0.92, 0.74 + 0.14 * distinctive_cov + (0.04 if has_subject_bigram else 0.0))
                res_ok = _apply_period_check(
                    round(base_sc, 3),
                    f"Matched distinctive subject terms ({', '.join(matched_distinctive)}).",
                    "VARIATION",
                )
                res_ok.matched_terms = matched_distinctive
                res_ok.missing_terms = missing_distinctive
                return res_ok

        # 5c. Official short-title <-> full-title equivalence (e.g. 'State of Forest Report' <-> 'India/Indian State of Forest Report')
        if "state of forest report" in target_lower and "state of forest report" in cand_lower:
            res_ok = _apply_period_check(
                0.90,
                "Matched India State of Forest Report publication family.",
                "FAMILY_EDITION",
            )
            res_ok.matched_terms = ["state", "forest", "report"]
            return res_ok

        # 5d. Annual Report / Publication-family contextual match with organization corroboration
        if {"annual", "report"}.issubset(t_expanded) and {"annual", "report"}.issubset(c_expanded):
            org_ctx = " ".join(
                p for p in (organization or "", listing_title or "", link_text or "", extracted_text or "", candidate_url or "") if p
            ).lower()
            has_unrelated_entity = any(
                ent in cand_lower and ent not in target_lower
                for ent in ("bsnl", "mtnl", "trai", "iti ", "tcil", "cdot", "c-dot", "bharat sanchar")
            )
            if not has_unrelated_entity:
                org_tokens = {
                    w for w in clean_text(organization or "").split()
                    if w not in cls.GENERIC_WORDS and len(w) > 1
                }
                org_expanded = expand_tokens(list(org_tokens))
                url_host = (urlparse(candidate_url or "").netloc or "").lower()
                corroborated = (
                    bool((t_expanded & c_expanded) - {"annual", "report"})
                    or bool(t_expanded & org_expanded)
                    or ("dot.gov.in" in url_host and ("dot" in t_expanded or "telecommunications" in t_expanded or "communications" in org_ctx))
                )
                if corroborated:
                    res_ok = _apply_period_check(
                        0.87,
                        "Matched Annual Report publication family with organization/context corroboration.",
                        "FAMILY_EDITION",
                    )
                    res_ok.matched_terms = sorted((t_expanded & (c_expanded | org_expanded)) | {"annual", "report"})
                    res_ok.missing_terms = sorted(t_expanded - set(res_ok.matched_terms))
                    return res_ok

        # Candidate rejected: shares only generic words (e.g. population, india, etc.)
        cand_filename = os.path.basename(urlparse(candidate_url).path) if candidate_url else candidate_title
        missing_out = missing_distinctive or all_missing
        rej_reason = "Rejected: Candidate shares only generic terms. Core publication family keywords missing."
        logger.debug(
            "Publication match rejected | filename=%s | listing_title=%s | link_text=%s | parent_page=%s | pdf_title=%s | target=%s | matched=%s | missing=%s | reason=%s",
            cand_filename,
            listing_title or candidate_title,
            link_text or "",
            parent_page or "",
            pdf_title or "",
            target_raw,
            all_matched,
            missing_out,
            rej_reason,
        )
        return PublicationMatchResult(
            is_match=False,
            confidence_score=0.0,
            match_type="UNRELATED",
            match_reason=rej_reason,
            matched_terms=all_matched,
            missing_terms=missing_out,
        )

    @classmethod
    def sort_and_select_editions(
        cls,
        candidates: List[Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Sort matching publication candidates by edition recency and select the latest valid edition.

        Sorting Priority:
        1. Reporting Period / Publication Year (descending)
        2. Version / Volume number (descending)
        3. Publication Date (descending)
        4. Match Confidence Score (descending)
        """
        if not candidates:
            return None, []

        def edition_sort_key(item: Dict[str, Any]) -> Tuple[int, float, datetime, float]:
            d = normalize_to_utc(item.get("publication_date") or item.get("date"))
            ey = (
                item.get("publication_year")
                or item.get("end_year")
                or item.get("year")
                or item.get("extracted_year")
            )
            if not ey:
                p_str, s_yr, e_yr = parse_period_and_years(
                    str(item.get("title") or ""),
                    str(item.get("document_url") or item.get("url") or ""),
                )
                ey = e_yr or s_yr
                if ey:
                    item["extracted_year"] = ey
                if p_str and not item.get("extracted_period"):
                    item["extracted_period"] = p_str
            ey = ey or (d.year if d else 0)
            vol = item.get("version") or 0.0
            if not vol and item.get("volume"):
                # Parse numeric part of volume
                vm = re.search(r"\b(\d+(?:\.\d+)?)\b", str(item.get("volume")))
                if vm:
                    try:
                        vol = float(vm.group(1))
                    except ValueError:
                        pass
            d_val = d if d is not None else datetime(1970, 1, 1, tzinfo=timezone.utc)
            conf = float(item.get("confidence_score") or item.get("confidence") or 0.5)
            return (int(ey), float(vol), d_val, conf)

        sorted_cands = sorted(candidates, key=edition_sort_key, reverse=True)
        if not sorted_cands:
            return None, []

        top_cand = sorted_cands[0]
        top_cand["is_latest"] = True
        top_cand["is_selected"] = True
        top_cand["is_historical"] = False

        for cand in sorted_cands[1:]:
            cand["is_latest"] = False
            cand["is_selected"] = False
            cand["is_historical"] = True

        return top_cand, sorted_cands


def _cand_get(cand: Any, key: str, default: Any = None) -> Any:
    if isinstance(cand, dict):
        return cand.get(key, default)
    return getattr(cand, key, default)


def _cand_set(cand: Any, key: str, value: Any) -> None:
    if isinstance(cand, dict):
        cand[key] = value
    else:
        setattr(cand, key, value)


def _canonical_dedup_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("blob:"):
        return raw.lower()
    try:
        p = urlparse(raw)
        path = (p.path or "").rstrip("/").lower()
        return f"{p.scheme.lower()}://{p.netloc.lower()}{path}?{p.query}".rstrip("?")
    except Exception:
        return raw.lower()


def _normalized_title_identity(title: str, url: str = "") -> str:
    t = re.sub(r"\.(?:xlsx|xls|xlsm|pdf|csv|zip|doc|docx)\b", " ", title or "", flags=re.IGNORECASE)
    t = re.sub(r"\b\d+(?:\.\d+)?\s*(?:kb|mb|gb)\b", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"'s\b", "", t, flags=re.IGNORECASE)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    tokens = []
    for w in t.split():
        if w in ("scb", "scbs"):
            tokens.extend(["scheduled", "commercial", "banks"])
        elif w in ("rrb", "rrbs"):
            tokens.extend(["regional", "rural", "banks"])
        elif w in ("psb", "psbs"):
            tokens.extend(["public", "sector", "banks"])
        else:
            tokens.append(w)
    return " ".join(tokens)


def deduplicate_candidates(
    candidates: List[Any],
    source_identity: Optional[str] = None,
) -> List[Any]:
    """Deduplicate candidates representing the same underlying publication.

    Merges by:
    - Identical non-empty SHA-256
    - Identical canonical URL
    - Identical normalized title + table number + reporting period/year

    Never merges genuinely different reporting periods or different table numbers.
    """
    if not candidates:
        return []

    def _quality_rank(c: Any) -> Tuple[int, int, int, float, int]:
        val_ok = 1 if str(_cand_get(c, "validation_status") or "").upper() == "VALID" else 0
        has_sha = 1 if _cand_get(c, "sha256") else 0
        url_l = str(_cand_get(c, "document_url") or _cand_get(c, "url") or "").lower()
        non_ephem = 0 if (not url_l or url_l.startswith("blob:") or "raylight" in url_l) else 1
        conf = float(_cand_get(c, "confidence_score") or 0.0)
        has_period = 1 if (_cand_get(c, "reporting_period") or _cand_get(c, "publication_period") or _cand_get(c, "publication_year")) else 0
        return (val_ok, has_sha, non_ephem, conf, has_period)

    deduped: List[Any] = []
    by_sha: Dict[str, int] = {}
    by_url: Dict[str, int] = {}
    by_title_period: Dict[Tuple[str, str, str], int] = {}

    tbl_re = re.compile(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b|\b(\d+\.\d+)\b", re.IGNORECASE)

    for cand in candidates:
        sha = str(_cand_get(cand, "sha256") or "").strip().lower()
        doc_url = str(_cand_get(cand, "document_url") or _cand_get(cand, "url") or "")
        canon_u = _canonical_dedup_url(doc_url)
        title = str(_cand_get(cand, "title") or "")
        norm_title = _normalized_title_identity(title, doc_url)

        period_str = str(_cand_get(cand, "reporting_period") or _cand_get(cand, "publication_period") or "").strip().lower()
        pub_yr = str(_cand_get(cand, "publication_year") or _cand_get(cand, "extracted_year") or "").strip()
        if not period_str and not pub_yr:
            p_p, p_sy, p_ey = parse_period_and_years(title, doc_url)
            period_str = (p_p or "").strip().lower()
            pub_yr = str(p_ey or p_sy or "").strip()
        period_key = period_str or pub_yr or ""

        t_m = tbl_re.search(f"{title} {doc_url}")
        tbl_num = (t_m.group(1) or t_m.group(2)) if t_m else ""
        tp_key = (norm_title, tbl_num, period_key) if norm_title else None

        existing_idx: Optional[int] = None
        if sha and sha in by_sha:
            existing_idx = by_sha[sha]
        elif canon_u and not canon_u.startswith("blob:") and canon_u in by_url:
            existing_idx = by_url[canon_u]
        elif tp_key and tp_key in by_title_period:
            existing_idx = by_title_period[tp_key]

        if existing_idx is not None:
            if _quality_rank(cand) > _quality_rank(deduped[existing_idx]):
                deduped[existing_idx] = cand
            continue

        idx = len(deduped)
        deduped.append(cand)
        if sha:
            by_sha[sha] = idx
        if canon_u and not canon_u.startswith("blob:"):
            by_url[canon_u] = idx
        if tp_key:
            by_title_period[tp_key] = idx

    return deduped


def select_best_candidate_with_ambiguity(
    candidates: List[Any],
    target_publication: Optional[str] = None,
) -> Tuple[Optional[Any], bool, str]:
    """Select the highest-confidence candidate or report ambiguity.

    Returns:
        (selected_candidate_or_None, requires_user_selection, explanation)
    """
    if not candidates:
        return None, False, "No matching candidates available."

    for c in candidates:
        _cand_set(c, "is_selected", False)

    top = candidates[0]
    top_score = float(_cand_get(top, "confidence_score") or 0.0)
    top_title = str(_cand_get(top, "title") or "")

    if top_score < 0.65:
        return None, True, f"Top candidate '{top_title}' has insufficient confidence ({top_score:.2f})."

    if len(candidates) == 1:
        _cand_set(top, "is_selected", True)
        _cand_set(top, "is_latest", True)
        return top, False, f"Automatically selected unique matching publication '{top_title}'."

    second = candidates[1]
    second_score = float(_cand_get(second, "confidence_score") or 0.0)
    lead = top_score - second_score

    # Check if top and second are genuinely different publications with nearly identical scores
    top_norm = _normalized_title_identity(top_title)
    sec_norm = _normalized_title_identity(str(_cand_get(second, "title") or ""))
    top_yr = int(_cand_get(top, "publication_year") or _cand_get(top, "extracted_year") or 0)
    sec_yr = int(_cand_get(second, "publication_year") or _cand_get(second, "extracted_year") or 0)

    if top_score >= 0.80 and lead >= 0.06:
        _cand_set(top, "is_selected", True)
        _cand_set(top, "is_latest", True)
        return top, False, f"Automatically selected highest-confidence match '{top_title}' ({top_score:.2f})."

    if top_norm == sec_norm and top_yr > sec_yr:
        _cand_set(top, "is_selected", True)
        _cand_set(top, "is_latest", True)
        return top, False, f"Automatically selected latest edition '{top_title}' ({top_yr})."

    return (
        None,
        True,
        f"Ambiguous match: {len(candidates)} distinct publications scored similarly "
        f"(top: '{top_title}' at {top_score:.2f} vs '{_cand_get(second, 'title')}' at {second_score:.2f}). Please select one.",
    )


_GENERIC_DOWNLOAD_LABELS = frozenset({
    "download",
    "download pdf",
    "download excel",
    "download xlsx",
    "download xls",
    "download csv",
    "download zip",
    "download report",
    "download data",
    "download file",
    "download document",
    "click here",
    "view",
    "view pdf",
    "view report",
    "visibility",
    "visibility view",
    "pdf",
    "excel",
    "xlsx",
    "xls",
    "csv",
    "zip",
    "open",
    "open pdf",
    "link",
    "read more",
    "get data",
    "देखें",
    "डाउनलोड",
    "डाउनलोड करें",
    "यहाँ क्लिक करें",
})
_GENERIC_DOWNLOAD_RE = re.compile(
    r"^(?:download|view|open|click|get)\s+(?:pdf|excel|xlsx|xls|csv|zip|file|report|data|document|here)$",
    re.IGNORECASE,
)


def is_generic_download_label(text: Optional[str]) -> bool:
    """Return True if an anchor's text is a generic action label rather than a publication title."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip()).lower()
    cleaned = re.sub(
        r"\s*\(\s*(?:english|hindi|en|hi|pdf|excel|xlsx|xls|csv|zip|\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes))\s*\)\s*",
        " ",
        cleaned,
    ).strip()
    if not cleaned:
        return True
    if cleaned in ("view all", "visibility view all", "view details", "more details"):
        return True
    return cleaned in _GENERIC_DOWNLOAD_LABELS or bool(_GENERIC_DOWNLOAD_RE.match(cleaned))


def extract_hostname(url_or_host: str) -> str:
    """Extract normalized lowercase hostname without port or www prefix."""
    if not url_or_host:
        return ""
    url_str = str(url_or_host).strip()
    if not url_str.startswith("http://") and not url_str.startswith("https://"):
        url_str = "https://" + url_str
    try:
        parsed = urlparse(url_str)
        host = (parsed.netloc or parsed.path).split(":")[0].lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def extract_registered_domain(url_or_host: str) -> str:
    """Extract registered base domain (e.g. 'udiseplus.gov.in', 'rbi.org.in', 'censusindia.gov.in')."""
    host = extract_hostname(url_or_host)
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    two_part = f"{parts[-2]}.{parts[-1]}"
    if two_part in KNOWN_MULTI_PART_TLDS and len(parts) >= 3:
        return f"{parts[-3]}.{two_part}"
    return f"{parts[-2]}.{parts[-1]}"


def is_domain_consistent(
    endpoint_url: Optional[str],
    candidate_url: Optional[str],
    source_url: Optional[str] = None,
    organization: Optional[str] = None,
) -> Tuple[bool, str]:
    """Check if candidate URL domain is consistent with endpoint or source organization.

    Returns:
        Tuple of (is_consistent: bool, reason_message: str).
    """
    cand_raw = str(candidate_url or endpoint_url or source_url or "").strip()
    if not cand_raw:
        return False, "Candidate has no URL and no reference URL is configured."

    # Relative URLs inherit the parent endpoint domain
    if cand_raw.startswith("/") or cand_raw.startswith("./") or not (cand_raw.startswith("http://") or cand_raw.startswith("https://")):
        return True, "Relative URL inherits endpoint domain."

    cand_host = extract_hostname(cand_raw)
    cand_base = extract_registered_domain(cand_raw)

    ref_urls = [u for u in [endpoint_url, source_url] if u]
    if not ref_urls:
        return True, "No reference URL configured; domain check skipped."

    for ref_url in ref_urls:
        ref_host = extract_hostname(ref_url)
        ref_base = extract_registered_domain(ref_url)

        # 1. Exact hostname match
        if cand_host == ref_host:
            return True, f"Candidate hostname '{cand_host}' matches reference hostname."

        # 2. Registered domain match (subdomain or CDN relationship)
        if cand_base == ref_base:
            return True, f"Candidate subdomain '{cand_host}' belongs to base domain '{cand_base}'."

        # 3. Known official document subdomains (e.g. rbidocs.rbi.org.in vs rbi.org.in)
        if ref_base in cand_host or cand_base in ref_host:
            return True, f"Candidate host '{cand_host}' matches base domain relationship '{ref_base}'."

    # 4. Organization-level consistency checks
    if organization:
        org_lower = organization.lower()
        if "reserve bank" in org_lower or "rbi" in org_lower:
            if "rbi.org.in" in cand_host or "rbidocs" in cand_host:
                return True, "Candidate domain is recognized as an official RBI host."
        if "census" in org_lower or "registrar general" in org_lower:
            if "censusindia.gov.in" in cand_host or "census" in cand_host:
                return True, "Candidate domain is recognized as an official Census host."
        if "udise" in org_lower:
            if "udiseplus.gov.in" in cand_host or "udise" in cand_host:
                return True, "Candidate domain is recognized as an official UDISE host."
        if "niti" in org_lower:
            if "niti.gov.in" in cand_host or "niti" in cand_host:
                return True, "Candidate domain is recognized as an official NITI Aayog host."
        if "mospi" in org_lower or "statistics" in org_lower:
            if "mospi.gov.in" in cand_host or "mospi.nic.in" in cand_host:
                return True, "Candidate domain is recognized as an official MoSPI host."

    return False, f"Candidate domain '{cand_host}' does not belong to configured endpoint domain '{extract_hostname(endpoint_url or source_url or '')}'."


def parse_period_and_years(
    title: str, url: str = ""
) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Extract reporting period string, start year, and end year."""
    for idx, raw_text in enumerate([title, url]):
        if not raw_text:
            continue
        is_url = idx == 1
        text_to_search = re.sub(r"(\d{4})_(\d{2,4})", r"\1-\2", str(raw_text)).replace("_", " ")
        # Ignore issue/publish date year when extracting the report coverage year
        stripped_issue = re.sub(r"\b(?:issued|published|released|dated)\s+(?:on\s+)?(?:\d{1,2}\s+)?[a-zA-Z]+\s+\d{4}\b", "", text_to_search, flags=re.IGNORECASE)
        if re.search(r"\b(19\d{2}|20\d{2})\b", stripped_issue):
            text_to_search = stripped_issue

        # Ignore historical baseline phrasing like "since 2005-06" / "from 2005-06" when determining
        # publication/edition year so "since 2005-06" does not masquerade as edition year 2005.
        if not is_url:
            stripped_since = re.sub(
                r"\b(?:since|from)\s+(?:FY\s*[-–—/]?\s*)?(?:19\d{2}|20\d{2})(?:\s*[-–—/]\s*(?:19\d{2}|20\d{2}|\d{2}))?\b",
                "",
                text_to_search,
                flags=re.IGNORECASE,
            )
            if stripped_since.strip() != text_to_search.strip():
                if re.search(r"\b(19\d{2}|20\d{2})\b", stripped_since):
                    text_to_search = stripped_since
                else:
                    # Only "since 2005-06" was in the title; check URL for publication year (e.g. /2024-01/)
                    if url:
                        m_drupal = re.search(r"/sites/default/files/(20\d{2})-(0[1-9]|1[0-2])/", str(url))
                        if m_drupal:
                            yr_val = int(m_drupal.group(1))
                            return str(yr_val), yr_val, yr_val
                    continue

        # Try multi-year range first (including FY 2024-25 / FY 2024-2025 / 2024–2025)
        for match in PERIOD_RANGE_PATTERN.finditer(text_to_search):
            s_str, e_str = match.group(1), match.group(2)
            start_year = int(s_str)
            if len(e_str) == 2:
                s_2d = int(s_str[-2:])
                e_2d = int(e_str)
                # Valid fiscal year range e.g. 2024-25, 2023-24, 1999-00, or 2023-26
                is_valid_fy = (e_2d == (s_2d + 1) % 100) or (0 <= (e_2d - s_2d) % 100 <= 10)
                # If it looks like a month (e.g. 2023-07 in URL /2023-07/) and not valid FY
                if not is_valid_fy or (e_str.startswith("0") and s_2d != 99):
                    continue
                if s_2d == 99 and e_2d == 0:
                    end_year = start_year + 1
                else:
                    end_year = int(s_str[:2] + e_str)
            else:
                end_year = int(e_str)
                if not (start_year <= end_year <= start_year + 10):
                    continue
            period_str = f"{start_year}-{end_year}"
            return period_str, start_year, end_year

        # Try 2-digit FY range (e.g. FY 24-25 / FY24-25)
        short_fy = SHORT_FY_PATTERN.search(text_to_search)
        if short_fy:
            s_val = int("20" + short_fy.group(1))
            e_val = int("20" + short_fy.group(2))
            return f"{s_val}-{e_val}", s_val, e_val

        # For URLs, strip CMS upload date path segments (/wp-content/uploads/2026/03/ or /uploads/2026/03/)
        # so an upload timestamp does not masquerade as the publication edition year.
        single_year_text = text_to_search
        if is_url:
            single_year_text = re.sub(
                r"/(?:wp-content/)?uploads/(?:19|20)\d{2}/(?:0[1-9]|1[0-2])/",
                "/",
                single_year_text,
                flags=re.IGNORECASE,
            )

        # Try single year
        years = [int(m) for m in SINGLE_YEAR_PATTERN.findall(single_year_text) if 1900 <= int(m) <= 2100]
        if years:
            year_val = max(years)
            return str(year_val), year_val, year_val

    return None, None, None


def extract_edition_and_version(
    title: str, url: str = ""
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """Extract edition string, numeric version float, and volume string from title/URL.

    Returns:
        Tuple of (edition_string, version_float, volume_string).
    """
    edition_str: Optional[str] = None
    version_val: Optional[float] = None
    volume_str: Optional[str] = None

    for text_to_search in [title, url]:
        if not text_to_search:
            continue

        # Check volume pattern e.g. "Volume 59-I", "Vol 59 No 1", "Vol 59-II", "Volume 45"
        vol_match = re.search(
            r"\b(?:Vol(?:ume)?\.?\s*(\d+)(?:\s*[-–—/]\s*([A-Za-z0-9]+)|\s+No\.?\s*(\d+))?)\b",
            text_to_search,
            re.IGNORECASE,
        )
        if vol_match and not volume_str:
            volume_str = vol_match.group(0).strip()
            vol_major = vol_match.group(1)
            version_val = float(vol_major)

        # Check edition name pattern e.g. "2024 Revised Edition", "2023-24", "FY 2024-25"
        if not edition_str:
            ed_match = EDITION_NAME_PATTERN.search(text_to_search)
            if ed_match:
                edition_str = ed_match.group(1).strip()

        if version_val is None:
            v_match = VERSION_PATTERN.search(text_to_search)
            if v_match:
                for grp in v_match.groups():
                    if grp:
                        try:
                            version_val = float(grp)
                            break
                        except ValueError:
                            pass

    if not edition_str and volume_str:
        edition_str = volume_str

    return edition_str, version_val, volume_str


def parse_version_edition(title: str, url: str = "") -> Optional[float]:
    """Extract numeric version, volume, or edition tag."""
    _, version_val, _ = extract_edition_and_version(title, url)
    return version_val


def validate_candidate_relevance(
    candidate: Dict[str, Any],
    table_name: Optional[str] = None,
    publication_name: Optional[str] = None,
    publication_target: Optional[str] = None,
    publication_section: Optional[str] = None,
    publication_keywords: Optional[str] = None,
    publication_exclude_keywords: Optional[str] = None,
    organization: Optional[str] = None,
    endpoint_url: Optional[str] = None,
    source_url: Optional[str] = None,
) -> Tuple[bool, str]:
    """Evaluate candidate relevance using configuration-driven publication targeting.

    Deterministic matching hierarchy:
    1. Exclusion keywords check -> REJECT if matched.
    2. Source / domain & organization consistency check -> REJECT if inconsistent.
    3. Publication section matching -> REJECT if section context contradicts configuration.
    4. Publication target matching (strongest signal) -> REJECT if target does not match.
    5. Required keywords matching -> REJECT if required keywords are missing.
    6. Fallback relevance (table_name/publication_name) when target is not explicitly set.

    Returns:
        Tuple of (is_valid: bool, decision_reason: str).
    """
    cand_title = str(candidate.get("title") or "").strip()
    cand_url = str(candidate.get("url") or candidate.get("document_url") or "").strip()
    cand_section = str(candidate.get("section") or candidate.get("category") or "").strip()
    cand_text_lower = f"{cand_title} {cand_section} {cand_url}".lower()

    tbl_str = (table_name or "").lower()
    pub_str = (publication_name or "").lower()
    target_str = (publication_target or "").lower().strip()
    sec_str = (publication_section or "").lower().strip()
    org_str = (organization or "").lower().strip()
    ep_str = (endpoint_url or "").lower().strip()
    src_str = (source_url or "").lower().strip()

    # ---------------------------------------------------------
    # Stage 1: Exclusion Keywords Check
    # ---------------------------------------------------------
    if publication_exclude_keywords:
        exclude_tokens = [
            k.strip().lower()
            for k in re.split(r"[,;\n]+", publication_exclude_keywords)
            if k.strip()
        ]
        for ex_kw in exclude_tokens:
            if ex_kw in cand_text_lower:
                reason = f"Candidate matches exclude keyword '{ex_kw}'."
                logger.debug("Candidate relevance rejected on exclusion keyword: %s", reason)
                return False, reason

    # ---------------------------------------------------------
    # Stage 2: Source & Domain Consistency Check
    # ---------------------------------------------------------
    is_consistent, domain_reason = is_domain_consistent(
        endpoint_url=endpoint_url,
        candidate_url=cand_url,
        source_url=source_url,
        organization=organization,
    )
    if not is_consistent:
        logger.debug("Candidate relevance rejected on domain check: %s", domain_reason)
        return False, f"Candidate organization/domain/publication identity does not match configured HBS-IS table: {domain_reason}"

    # Cross-Organization Marker Conflict Check
    target_org_key = None
    for key, rule in ORGANIZATION_CONFLICT_RULES.items():
        if any(alias in org_str for alias in rule["aliases"]):
            target_org_key = key
            break

    if target_org_key:
        for other_key, other_rule in ORGANIZATION_CONFLICT_RULES.items():
            if other_key == target_org_key:
                continue
            for marker in other_rule["markers"]:
                if marker in cand_text_lower:
                    if (
                        marker not in tbl_str
                        and marker not in pub_str
                        and marker not in target_str
                        and marker not in org_str
                        and marker not in ep_str
                        and marker not in src_str
                    ):
                        reason = (
                            f"Candidate contains conflicting markers for {other_key} ('{marker}'), "
                            f"which does not match table organization '{organization}'."
                        )
                        logger.debug("Candidate relevance rejected on org conflict: %s", reason)
                        return False, f"Candidate organization/domain/publication identity does not match configured HBS-IS table: {reason}"

    # Cross-Topic Conflict Check (prevent e.g. Maternal Mortality Bulletin matching Death Rate table)
    topic_conflicts = {
        "maternal": {"maternal", "mmr", "maternal mortality"},
        "life_tables": {"abridged life", "life tables", "life expectancy", "srsalt"},
    }
    for topic_name, markers in topic_conflicts.items():
        if any(m in cand_text_lower for m in markers):
            has_topic_in_config = any(
                m in tbl_str or m in pub_str or m in target_str or m in sec_str
                for m in markers
            )
            if not has_topic_in_config:
                if topic_name == "maternal" and ("death" in tbl_str or "birth" in tbl_str or "death" in pub_str):
                    reason = f"Candidate is for maternal mortality ('{topic_name}'), which contradicts configured table topic '{table_name}'."
                    logger.debug("Candidate relevance rejected on topic conflict: %s", reason)
                    return False, reason
                elif topic_name == "life_tables" and ("death" in tbl_str or "birth" in tbl_str or "bulletin" in target_str):
                    reason = f"Candidate is for life tables ('{topic_name}'), which contradicts configured table topic '{table_name}'."
                    logger.debug("Candidate relevance rejected on topic conflict: %s", reason)
                    return False, reason

    # ---------------------------------------------------------
    # Stage 3: Publication Section Target Matching
    # ---------------------------------------------------------
    if sec_str:
        sec_norm = re.sub(r"[\s\-_–—()]+", " ", sec_str.lower()).strip()
        sec_distinguishing_tokens = [
            w for w in re.findall(r"[a-zA-Z0-9]{3,}", sec_str)
            if w not in STOP_WORDS and w not in {"udise", "rbi", "niti", "mospi", "census", "cbhi"}
        ]
        if cand_section:
            cand_sec_lower = cand_section.lower()
            cand_sec_norm = re.sub(r"[\s\-_–—()]+", " ", cand_sec_lower).strip()
            exact_phrase_match = (
                (sec_str in cand_sec_lower)
                or (cand_sec_lower in sec_str)
                or (bool(sec_norm) and sec_norm in cand_sec_norm)
                or (bool(sec_norm) and cand_sec_norm in sec_norm)
            )
            token_match = False
            if sec_distinguishing_tokens:
                matched_cnt = sum(1 for tk in sec_distinguishing_tokens if tk in cand_sec_lower)
                if matched_cnt >= max(1, len(sec_distinguishing_tokens) // 2):
                    token_match = True

            section_matched = (
                exact_phrase_match
                or token_match
                or (sec_str in cand_text_lower)
                or (bool(sec_norm) and sec_norm in re.sub(r"[\s\-_–—()]+", " ", cand_text_lower))
                or (bool(sec_norm) and sec_norm in re.sub(r"[\s\-_–—()]+", " ", cand_title.lower()))
            )
            if not section_matched:
                reason = f"Candidate section '{cand_section}' does not match configured publication section '{publication_section}'."
                logger.debug("Candidate relevance rejected on section mismatch: %s", reason)
                return False, reason

    # ---------------------------------------------------------
    # Stage 4: Publication Target Matching (Intelligent Family Matcher)
    # ---------------------------------------------------------
    if target_str:
        family_match = PublicationFamilyMatcher.match_candidate(
            target_publication=publication_target,
            candidate_title=cand_title,
            candidate_url=cand_url,
        )
        if not family_match.is_match:
            logger.debug("Candidate relevance rejected on publication target mismatch: %s", family_match.match_reason)
            return False, family_match.match_reason

        candidate["match_reason"] = family_match.match_reason
        candidate["confidence_score"] = family_match.confidence_score
        if family_match.extracted_year and not candidate.get("year"):
            candidate["year"] = family_match.extracted_year
            candidate["publication_year"] = family_match.extracted_year
        if family_match.extracted_period and not candidate.get("period"):
            candidate["period"] = family_match.extracted_period
            candidate["publication_period"] = family_match.extracted_period
        if family_match.extracted_volume and not candidate.get("volume"):
            candidate["volume"] = family_match.extracted_volume

    # ---------------------------------------------------------
    # Stage 5: Optional Supporting Publication Keywords Boost
    # (Optional keywords provide supporting evidence; missing keywords must not reject a relevant match)
    # ---------------------------------------------------------
    if publication_keywords:
        optional_keywords = [
            k.strip().lower()
            for k in re.split(r"[,;\n]+", publication_keywords)
            if k.strip()
        ]
        if optional_keywords:
            matched_kws = []
            for kw in optional_keywords:
                if len(kw) <= 4:
                    if re.search(rf"\b{re.escape(kw)}\b", cand_text_lower):
                        matched_kws.append(kw)
                else:
                    if kw in cand_text_lower:
                        matched_kws.append(kw)
            if matched_kws:
                candidate["matched_keywords"] = matched_kws
                prev_score = float(candidate.get("confidence_score") or 0.75)
                candidate["confidence_score"] = min(1.0, prev_score + min(0.06, 0.02 * len(matched_kws)))
            elif not target_str and not sec_str and not table_name and not publication_name:
                reason = f"Candidate does not match configured publication keywords '{publication_keywords}'."
                logger.debug("Candidate relevance rejected when no title/target was configured: %s", reason)
                return False, reason

    # ---------------------------------------------------------
    # Stage 6: Fallback Relevance (When target is not configured)
    # ---------------------------------------------------------
    if not target_str and not sec_str and not publication_keywords:
        if table_name or publication_name:
            target_keywords: Set[str] = set()
            for src in (table_name, publication_name):
                if src:
                    words = re.findall(r"[a-zA-Z]{3,}", src.lower())
                    target_keywords.update(w for w in words if w not in STOP_WORDS)

            # Specialized topic indicators to prevent cross-topic mixups
            special_topics = {
                "birth": {"birth", "natural growth"},
                "death": {"death", "mortality"},
                "infant": {"infant", "imr", "infant mortality"},
                "maternal": {"maternal", "mmr", "maternal mortality"},
                "fertility": {"fertility", "tfr", "total fertility"},
                "life expectancy": {"life expectancy", "abridged life", "expectation of life", "life tables", "srsalt"},
                "enrolment": {"gross enrolment", "enrolment", "ger", "gpi", "gender parity"},
                "unemployment": {"unemployment", "labour force", "plfs", "worker population"},
                "poverty": {"poverty", "multidimensional", "mpi"},
                "tourist": {"tourist", "tourism"},
                "anaemic": {"anaemic", "anaemia", "women aged", "children aged"},
                "hospital": {"hospital", "beds", "government hospitals"},
                "doctors": {"doctors", "specialists", "health infrastructure"},
            }

            active_table_topic = None
            for topic_key, topic_words in special_topics.items():
                if any(w in tbl_str or w in pub_str for w in topic_words):
                    active_table_topic = topic_key
                    break

            if active_table_topic:
                for other_topic, other_words in special_topics.items():
                    if other_topic == active_table_topic:
                        continue
                    cand_has_other = any(w in cand_text_lower for w in other_words)
                    cand_has_current = any(w in cand_text_lower for w in special_topics[active_table_topic])
                    if cand_has_other and not cand_has_current:
                        reason = (
                            f"Candidate publication '{cand_title}' relates to '{other_topic}', "
                            f"which does not match table topic '{active_table_topic}'."
                        )
                        logger.debug("Candidate relevance rejected on topic mismatch: %s", reason)
                        return False, f"Candidate organization/domain/publication identity does not match configured HBS-IS table: {reason}"

            if target_keywords:
                has_keyword_match = any(kw in cand_text_lower for kw in target_keywords)
                endpoint_path_match = False
                if endpoint_url and cand_url:
                    ep_parsed = urlparse(endpoint_url)
                    if ep_parsed.path and len(ep_parsed.path) > 3 and ep_parsed.path.lower() in cand_url.lower():
                        endpoint_path_match = True

                if not has_keyword_match and not endpoint_path_match:
                    reason = (
                        f"Candidate title '{cand_title}' has no semantic overlap with configured "
                        f"table '{table_name}' / publication '{publication_name}'."
                    )
                    logger.debug("Candidate relevance rejected on semantic overlap: %s", reason)
                    return False, f"Candidate organization/domain/publication identity does not match configured HBS-IS table: {reason}"
        else:
            return False, "PUBLICATION_TARGET_NOT_CONFIGURED: Neither publication_target nor publication_section is configured for this table."

    return True, "Matched publication target and section." if (target_str or sec_str) else "Candidate matches domain, organization, and publication identity."


def get_candidate_dedup_key(
    cand: Dict[str, Any],
    source_identity: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Generate a stable deduplication key for a candidate based on source + publication identity + document/resource URL."""
    source_key = (
        cand.get("source_domain")
        or cand.get("parent_domain")
        or (urlparse(cand.get("url") or "").netloc if cand.get("url") else "")
        or str(source_identity or "")
    ).strip().lower()

    pub_identity = (
        cand.get("title")
        or cand.get("candidate_display_text")
        or cand.get("display_text")
        or cand.get("edition")
        or ""
    ).strip().lower()

    doc_url = (
        cand.get("document_url")
        or cand.get("resolved_url")
        or cand.get("resolved_absolute_url")
        or cand.get("url")
        or cand.get("candidate_href")
        or ""
    ).strip().rstrip("/").lower()

    return (source_key, pub_identity, doc_url)


def filter_and_validate_candidates(
    candidates: List[Dict[str, Any]],
    table_name: Optional[str] = None,
    publication_name: Optional[str] = None,
    publication_target: Optional[str] = None,
    publication_section: Optional[str] = None,
    publication_keywords: Optional[str] = None,
    publication_exclude_keywords: Optional[str] = None,
    organization: Optional[str] = None,
    endpoint_url: Optional[str] = None,
    source_url: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Validate each candidate publication against table/source identity and configuration.
    Applies stable deduplication first to eliminate duplicate evaluations and logs.

    Returns:
        Tuple of (accepted_candidates_list, rejected_candidates_list_with_reasons).
    """
    deduped_candidates = deduplicate_candidates(candidates, source_identity=organization or source_url)
    accepted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []

    for cand in deduped_candidates:
        is_valid, reason = validate_candidate_relevance(
            candidate=cand,
            table_name=table_name,
            publication_name=publication_name,
            publication_target=publication_target,
            publication_section=publication_section,
            publication_keywords=publication_keywords,
            publication_exclude_keywords=publication_exclude_keywords,
            organization=organization,
            endpoint_url=endpoint_url,
            source_url=source_url,
        )

        title = cand.get("title") or "Untitled"
        url = cand.get("url") or ""

        if is_valid:
            logger.info(
                "Candidate: %r | URL: %s | Decision: ACCEPTED | Reason: %s",
                title,
                url,
                reason,
            )
            cand_copy = dict(cand)
            cand_copy["is_valid"] = True
            cand_copy["decision"] = "ACCEPTED"
            cand_copy["reason"] = reason
            accepted.append(cand_copy)
        else:
            logger.warning(
                "Candidate: %r | URL: %s | Decision: REJECTED | Reason: %s",
                title,
                url,
                reason,
            )
            cand_copy = dict(cand)
            cand_copy["is_valid"] = False
            cand_copy["decision"] = "REJECTED"
            cand_copy["reason"] = reason
            cand_copy["rejection_reason"] = reason
            rejected.append(cand_copy)

    return accepted, rejected


def rank_and_select_latest_candidate(
    candidates: List[Dict[str, Any]],
    table_name: Optional[str] = None,
    publication_name: Optional[str] = None,
    publication_target: Optional[str] = None,
    publication_section: Optional[str] = None,
    publication_variant: Optional[str] = None,
    publication_keywords: Optional[str] = None,
    publication_exclude_keywords: Optional[str] = None,
    organization: Optional[str] = None,
    endpoint_url: Optional[str] = None,
    source_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select the newest publication candidate using the deterministic 4-level ranking hierarchy
    followed by edition-scoped variant selection.

    Hierarchy:
        1. Publication Date (descending)
        2. Reporting Period / End Year (descending)
        3. Version / Edition / Volume number (descending)
        4. Page Order Index (ascending - preserves original visual/DOM priority)

    Variant Selection:
        If `publication_variant` is configured, searches strictly among candidates belonging
        to the highest-ranked edition. Returns None if the variant is missing for the latest edition.

    Returns:
        The highest-ranking relevant candidate matching configured variant, or None.
    """
    if not candidates:
        return None

    if is_latest_target(publication_target):
        latest_res = rank_latest_mode_candidates(
            candidates,
            publication_keywords=publication_keywords,
            publication_exclude_keywords=publication_exclude_keywords,
        )
        return latest_res["selected"]

    # Filter candidates for relevance if filtering parameters are supplied
    has_filter_params = any([
        table_name,
        publication_name,
        publication_target,
        publication_section,
        publication_keywords,
        publication_exclude_keywords,
        organization,
        endpoint_url,
        source_url,
    ])
    if has_filter_params:
        if candidates and all("is_valid" in c for c in candidates):
            # Already evaluated and filtered; avoid re-filtering and duplicate logging
            accepted_candidates = [c for c in candidates if c.get("is_valid") is True]
        else:
            accepted_candidates, _ = filter_and_validate_candidates(
                candidates,
                table_name=table_name,
                publication_name=publication_name,
                publication_target=publication_target,
                publication_section=publication_section,
                publication_keywords=publication_keywords,
                publication_exclude_keywords=publication_exclude_keywords,
                organization=organization,
                endpoint_url=endpoint_url,
                source_url=source_url,
            )
    else:
        accepted_candidates = deduplicate_candidates(candidates, source_identity=organization or source_url)

    if not accepted_candidates:
        return None

    # Enrich candidates with parsed metadata if not already present
    for c in accepted_candidates:
        t = c.get("title", "")
        u = c.get("url", "")
        idno = c.get("idno", "")
        search_text = f"{t} {idno}".strip()
        if not c.get("period") or not c.get("end_year"):
            p, sy, ey = parse_period_and_years(search_text, u)
            if p:
                c["period"] = p
                c["start_year"] = sy
                c["end_year"] = ey
        if c.get("version") is None:
            c["version"] = parse_version_edition(search_text, u)
        if not c.get("edition"):
            ed_str, _, vol_str = extract_edition_and_version(search_text, u)
            c["edition"] = ed_str or vol_str or c.get("period")

    def sort_key(item: Dict[str, Any]) -> Tuple[int, int, float, float, datetime, int]:
        # Level 1: End year of publication edition / reporting period (chronological edition)
        d = normalize_to_utc(item.get("date"))
        ey = item.get("end_year") or item.get("year") or (d.year if d else 0)

        # Level 2: Start year (distinguishes e.g. 2024 calendar vs 2023-24 fiscal range)
        sy = item.get("start_year") or item.get("year") or (d.year if d else ey)

        # Level 3: Relevance confidence score (rounded to 2 decimals)
        conf = round(float(item.get("confidence_score") or 0.0), 2)

        # Level 4: Version / Volume / Edition number (e.g. Vol 59.1 > Vol 45.1)
        v = item.get("version") or 0.0

        # Level 5: Publication release date (within the same edition)
        d_val = d if d is not None else datetime(1970, 1, 1, tzinfo=timezone.utc)

        # Level 6: Order index tie-break (earlier position in original list is preferred)
        order_idx = -(item.get("order_index") if item.get("order_index") is not None else 9999)

        return (ey, sy, conf, v, d_val, order_idx)

    sorted_candidates = sorted(accepted_candidates, key=sort_key, reverse=True)
    if not sorted_candidates:
        return None

    for rank_idx, cand_item in enumerate(sorted_candidates, start=1):
        cand_item["rank_position"] = rank_idx
        cand_item["ranked_alternatives"] = [
            {
                "title": alt.get("title"),
                "url": alt.get("url"),
                "edition": alt.get("edition") or alt.get("period") or alt.get("end_year") or alt.get("year"),
                "confidence_score": alt.get("confidence_score"),
            }
            for alt in sorted_candidates
            if alt is not cand_item
        ][:10]

    top_candidate = sorted_candidates[0]
    top_d = normalize_to_utc(top_candidate.get("date"))
    top_ey = top_candidate.get("end_year") or top_candidate.get("year") or (top_d.year if top_d else 0)
    top_sy = top_candidate.get("start_year") or top_candidate.get("year") or (top_d.year if top_d else top_ey)
    top_ver = top_candidate.get("version") or 0.0
    top_period = top_candidate.get("period")

    def is_same_edition(cand: Dict[str, Any]) -> bool:
        cand_d = normalize_to_utc(cand.get("date"))
        cand_ey = cand.get("end_year") or cand.get("year") or (cand_d.year if cand_d else 0)
        cand_sy = cand.get("start_year") or cand.get("year") or (cand_d.year if cand_d else cand_ey)
        cand_ver = cand.get("version") or 0.0
        cand_period = cand.get("period")

        if top_ey > 0 or cand_ey > 0:
            if top_ey == cand_ey:
                if top_period and cand_period:
                    return top_period == cand_period
                return top_sy == cand_sy
            return False
        if top_d is not None and cand_d is not None:
            return cand_d == top_d
        if top_ver > 0 or cand_ver > 0:
            return top_ver == cand_ver
        return True

    latest_edition_candidates = [c for c in sorted_candidates if is_same_edition(c)]

    if publication_variant and publication_variant.strip():
        var_clean = publication_variant.strip().lower()
        matching_variants = []
        for c in latest_edition_candidates:
            display_t = str(c.get("display_text") or c.get("candidate_display_text") or "")
            var_t = str(c.get("variant") or "")
            fname_t = str(c.get("file_name") or "")
            res_list = c.get("resources") or []
            res_t = " ".join(
                f"{r.get('title', '')} {r.get('name', '')} {r.get('link', '')} {r.get('url', '')}"
                for r in res_list if isinstance(r, dict)
            )
            attrs_t = " ".join(
                str(v) for v in (c.get("anchor_attributes") or {}).values()
                if isinstance(v, (str, list))
            )
            href_t = str(c.get("candidate_href") or c.get("raw_href") or "")
            c_text = (
                f"{c.get('title', '')} {display_t} {var_t} {fname_t} {attrs_t} {res_t} {href_t} "
                f"{c.get('url', '')} {c.get('document_url', '')} {c.get('section', '')} {c.get('parent_section', '')}"
            ).lower()

            # If variant does not start with "non", strip negated occurrences (e.g. "non-nep", "non nep")
            if not var_clean.startswith("non"):
                text_to_check = re.sub(rf"\bnon[-_\s]*{re.escape(var_clean)}\b", " ", c_text, flags=re.IGNORECASE)
            else:
                text_to_check = c_text

            has_var_match = False
            if len(var_clean) <= 4:
                if re.search(rf"\b{re.escape(var_clean)}\b", text_to_check):
                    has_var_match = True
            else:
                if var_clean in text_to_check:
                    has_var_match = True

            if has_var_match:
                matching_variants.append(c)

        if matching_variants:
            selected = matching_variants[0]
            # If selected has multiple resources, check if one specific resource matches the variant
            res_list = selected.get("resources") or []
            for r in res_list:
                if isinstance(r, dict):
                    r_text = f"{r.get('title', '')} {r.get('name', '')} {r.get('link', '')} {r.get('url', '')}".lower()
                    if var_clean in r_text or (len(var_clean) <= 4 and re.search(rf"\b{re.escape(var_clean)}\b", r_text)):
                        if r.get("link") or r.get("url"):
                            selected["document_url"] = r.get("link") or r.get("url")
                        if r.get("title") or r.get("file_name"):
                            selected["file_name"] = r.get("title") or r.get("file_name")
                        break
            selected["selected_variant"] = publication_variant
            return selected
        else:
            cand_trace = []
            for cand in latest_edition_candidates:
                cand_title = cand.get("title")
                cand_edition = cand.get("edition") or cand.get("period") or cand.get("end_year") or cand.get("year")
                cand_variant = cand.get("variant")
                cand_link_text = cand.get("display_text") or cand.get("candidate_display_text")
                cand_href = cand.get("candidate_href") or cand.get("raw_href") or cand.get("url")
                cand_section = cand.get("parent_section") or cand.get("section")
                cand_doc_url = cand.get("document_url") or cand.get("resolved_url") or cand.get("url")

                cand_trace.append(
                    f"[title='{cand_title}', edition='{cand_edition}', variant='{cand_variant}', "
                    f"link_text='{cand_link_text}', href='{cand_href}', parent_section='{cand_section}', "
                    f"resource_url='{cand_doc_url}']"
                )

            cand_diagnostics_str = "; ".join(cand_trace)
            _log_variant_not_found_warning(
                publication_variant=publication_variant,
                edition_key=str(top_period or top_ey or top_candidate.get("title")),
                candidate_count=len(latest_edition_candidates),
                cand_diagnostics_str=cand_diagnostics_str,
            )
            return None

    return sorted_candidates[0]


_MONTH_MAP: Dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def parse_recency_timestamp(text: str = "", raw_date: Any = None) -> Optional[datetime]:
    """Parse daily, monthly, quarterly, half-yearly, or annual dates into a UTC datetime for comparison."""
    if raw_date is not None:
        if isinstance(raw_date, datetime):
            return raw_date if raw_date.tzinfo else raw_date.replace(tzinfo=timezone.utc)
        raw_str = str(raw_date).strip()
        # Only trust raw_date directly if it has month/day granularity (not just a bare year like '2026' or '2025-26')
        if raw_str and not re.fullmatch(r"(?:19|20)\d{2}(?:[-/]\d{2,4})?", raw_str):
            norm = normalize_to_utc(raw_str)
            if norm and norm != datetime.min.replace(tzinfo=timezone.utc):
                return norm

    blob = (text or "").strip()
    if not blob:
        return None

    # ISO YYYY-MM-DD or YYYY/MM/DD
    m_iso = re.search(r"\b(19\d{2}|20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b", blob)
    if m_iso:
        try:
            return datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), tzinfo=timezone.utc)
        except ValueError:
            pass

    # DD-MM-YYYY or DD/MM/YYYY or DD.MM.YYYY
    m_dmy = re.search(r"\b(0?[1-9]|[12]\d|3[01])[-/.](0?[1-9]|1[0-2])[-/.](19\d{2}|20\d{2})\b", blob)
    if m_dmy:
        try:
            return datetime(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)), tzinfo=timezone.utc)
        except ValueError:
            pass

    # DD Month YYYY (e.g. 15 March 2026)
    m_dmony = re.search(
        r"\b(0?[1-9]|[12]\d|3[01])\s+([A-Za-z]{3,9})[,\s]+(19\d{2}|20\d{2})\b",
        blob,
    )
    if m_dmony:
        mon = _MONTH_MAP.get(m_dmony.group(2).lower())
        if mon:
            try:
                return datetime(int(m_dmony.group(3)), mon, int(m_dmony.group(1)), tzinfo=timezone.utc)
            except ValueError:
                pass

    # Month DD, YYYY (e.g. March 15, 2026)
    m_mondy = re.search(
        r"\b([A-Za-z]{3,9})\s+(0?[1-9]|[12]\d|3[01])[,\s]+(19\d{2}|20\d{2})\b",
        blob,
    )
    if m_mondy:
        mon = _MONTH_MAP.get(m_mondy.group(1).lower())
        if mon:
            try:
                return datetime(int(m_mondy.group(3)), mon, int(m_mondy.group(2)), tzinfo=timezone.utc)
            except ValueError:
                pass

    # Monthly: Month YYYY or YYYY-MM
    m_mony = re.search(r"\b([A-Za-z]{3,9})[-/\s,]+(19\d{2}|20\d{2})\b", blob)
    if m_mony:
        mon = _MONTH_MAP.get(m_mony.group(1).lower())
        if mon:
            return datetime(int(m_mony.group(2)), mon, 1, tzinfo=timezone.utc)

    m_ym = re.search(r"\b(19\d{2}|20\d{2})[-/](0?[1-9]|1[0-2])\b", blob)
    if m_ym:
        return datetime(int(m_ym.group(1)), int(m_ym.group(2)), 1, tzinfo=timezone.utc)

    # Quarterly: Q1-Q4 YYYY
    m_q = re.search(r"\bQ([1-4])[-\s]*(19\d{2}|20\d{2})\b", blob, re.IGNORECASE)
    if m_q:
        q_month = int(m_q.group(1)) * 3
        return datetime(int(m_q.group(2)), q_month, 1, tzinfo=timezone.utc)

    # Half-yearly: H1/H2 YYYY
    m_h = re.search(r"\bH([12])[-\s]*(19\d{2}|20\d{2})\b", blob, re.IGNORECASE)
    if m_h:
        h_month = 6 if m_h.group(1) == "1" else 12
        return datetime(int(m_h.group(2)), h_month, 1, tzinfo=timezone.utc)

    return None


def rank_latest_mode_candidates(
    candidates: List[Dict[str, Any]],
    publication_keywords: Optional[str] = None,
    publication_exclude_keywords: Optional[str] = None,
    explicit_newest_first: bool = False,
) -> Dict[str, Any]:
    """Rank candidates for reserved 'latest' target mode using strongest available recency evidence.

    Priority order:
      1. Explicit dataset/report publication date.
      2. Explicit last-updated or data-as-of timestamp.
      3. Reporting period or observation date.
      4. Edition date / year.
      5. Source-provided ordering ONLY when `explicit_newest_first` is True.
    """
    if not candidates:
        return {
            "selected": None,
            "ranked": [],
            "ambiguous": False,
            "date_established": False,
            "reason": "No candidates provided.",
        }

    # Filter out admin/navigation links and apply optional include/exclude keywords
    filtered: List[Dict[str, Any]] = []
    for c in candidates:
        title = str(c.get("title") or "").strip()
        url = str(c.get("url") or c.get("document_url") or "").strip()
        if publication_exclude_keywords:
            excl = [k.strip().lower() for k in re.split(r"[,;\n]+", publication_exclude_keywords) if k.strip()]
            blob_l = f"{title} {url}".lower()
            if any(ek in blob_l for ek in excl):
                continue
        m_res = PublicationFamilyMatcher.match_candidate("latest", title or url, url)
        if not m_res.is_match:
            continue
        if publication_keywords:
            reqs = [k.strip().lower() for k in re.split(r"[,;\n]+", publication_keywords) if k.strip()]
            blob_l = f"{title} {url} {c.get('section') or ''}".lower()
            if reqs and not any(rk in blob_l for rk in reqs):
                continue
        filtered.append(dict(c))

    if not filtered:
        return {
            "selected": None,
            "ranked": [],
            "ambiguous": False,
            "date_established": False,
            "reason": "No matching dataset or publication candidate found in latest mode.",
        }

    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    scored: List[Tuple[Tuple[int, datetime, datetime, datetime, int, int], Dict[str, Any], bool]] = []

    for idx, c in enumerate(filtered):
        title = str(c.get("title") or "")
        url = str(c.get("url") or c.get("document_url") or "")
        # 1. Explicit publication date
        pub_dt = parse_recency_timestamp("", c.get("publication_date") or c.get("date"))
        # 2. Explicit last-updated / data-as-of timestamp
        upd_dt = parse_recency_timestamp(
            title if re.search(r"\b(as on|as of|updated on|last updated)\b", title, re.IGNORECASE) else "",
            c.get("last_updated") or c.get("updated_at") or c.get("as_of_date"),
        )
        # 3. Reporting period or observation date
        obs_raw = c.get("observation_date") or c.get("reporting_period") or c.get("publication_period") or c.get("period")
        obs_dt = parse_recency_timestamp(f"{title} {url}", obs_raw)
        # 4. Edition date / year
        p_str, sy, ey = parse_period_and_years(f"{title} {obs_raw or ''}", url)
        ed_year = int(c.get("publication_year") or c.get("end_year") or c.get("year") or ey or sy or 0)

        has_evidence = bool(pub_dt or upd_dt or obs_dt or ed_year)
        # Tiered priority tuple (higher is newer; only compare same-tier evidence first)
        tier = (
            4 if pub_dt else (3 if upd_dt else (2 if obs_dt else (1 if ed_year else 0)))
        )
        order_score = -int(c.get("page_order_index", idx)) if explicit_newest_first else 0
        key = (
            tier,
            pub_dt or min_dt,
            upd_dt or min_dt,
            obs_dt or min_dt,
            ed_year,
            order_score,
        )
        scored.append((key, c, has_evidence))

    scored.sort(key=lambda x: x[0], reverse=True)
    ranked = [x[1] for x in scored]

    if len(ranked) == 1:
        has_ev = scored[0][2]
        return {
            "selected": ranked[0],
            "ranked": ranked,
            "ambiguous": False,
            "date_established": has_ev,
            "reason": (
                "Single valid latest candidate selected."
                if has_ev
                else "Single valid candidate selected; date could not be independently established."
            ),
        }

    # Multiple candidates: check if top two tie with zero recency evidence and no explicit_newest_first
    top_key = scored[0][0]
    second_key = scored[1][0]
    if not scored[0][2] and not explicit_newest_first:
        return {
            "selected": None,
            "ranked": ranked,
            "ambiguous": True,
            "date_established": False,
            "reason": "AMBIGUOUS_LATEST_CANDIDATE: Multiple candidates exist and recency cannot be determined reliably.",
        }
    if top_key == second_key and not explicit_newest_first:
        return {
            "selected": None,
            "ranked": ranked,
            "ambiguous": True,
            "date_established": scored[0][2],
            "reason": "AMBIGUOUS_LATEST_CANDIDATE: Top candidates have identical recency evidence without source ordering.",
        }

    return {
        "selected": ranked[0],
        "ranked": ranked,
        "ambiguous": False,
        "date_established": scored[0][2],
        "reason": "Latest candidate selected via deterministic recency ranking.",
    }


parse_version_number = parse_version_edition

__all__ = [
    "is_latest_target",
    "parse_recency_timestamp",
    "rank_latest_mode_candidates",
    "PublicationCandidate",
    "PublicationMatchResult",
    "PublicationFamilyMatcher",
    "extract_hostname",
    "extract_registered_domain",
    "is_domain_consistent",
    "parse_period_and_years",
    "extract_edition_and_version",
    "parse_version_edition",
    "parse_version_number",
    "validate_candidate_relevance",
    "get_candidate_dedup_key",
    "deduplicate_candidates",
    "filter_and_validate_candidates",
    "rank_and_select_latest_candidate",
]
