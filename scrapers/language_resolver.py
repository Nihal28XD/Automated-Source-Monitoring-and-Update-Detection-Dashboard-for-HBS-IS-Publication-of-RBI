"""Generic Language-Aware Website Discovery & English-First Selection Service.

Combines multi-signal language detection (HTML lang, meta tags, URL indicators,
language selectors/cookies/storage, and separate navigation vs. publication-listing
script analysis), real-mechanism-only English language switching (HTTP & Playwright
visible browser), per-origin+path verified preference caching, structured timing
and diagnostics, and multilingual (English <-> Hindi) candidate-matching fallback.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import urllib.parse

from bs4 import BeautifulSoup
import requests

from config.settings import settings
from scrapers.http_client import ProductionHTTPClient
from utils.constants import (
    DEFAULT_ACCEPT_LANGUAGE,
    DEFAULT_MONITOR_USER_AGENT,
)
from utils.exceptions import AccessDeniedError

logger = logging.getLogger("rbi_monitor.language_resolver")

# Devanagari Unicode Block: U+0900 - U+097F
DEVANAGARI_REGEX = re.compile(r"[\u0900-\u097F]")
LATIN_LETTER_REGEX = re.compile(r"[A-Za-z]")

# Non-language query params that should be preserved (especially pagination)
PAGINATION_QUERY_KEYS = ("page", "page_no", "pageno", "p", "offset", "start", "limit", "per_page", "page_size", "type", "category", "tab")

# Common language preference storage / cookie key hints
LANGUAGE_KEY_HINTS = (
    "preferredlanguage",
    "preferred_language",
    "lang",
    "language",
    "locale",
    "site_lang",
    "sitelang",
    "app_lang",
    "applang",
    "i18nextlng",
    "googtrans",
    "bhashini",
)

# Nukta folding (precomposed U+0958..U+095F + combining U+093C) so e.g. 'नज़र' == 'नजर'
_DEVANAGARI_NUKTA_MAP = str.maketrans({
    "\u0958": "\u0915",  # क़ -> क
    "\u0959": "\u0916",  # ख़ -> ख
    "\u095a": "\u0917",  # ग़ -> ग
    "\u095b": "\u091c",  # ज़ -> ज
    "\u095c": "\u0921",  # ड़ -> ड
    "\u095d": "\u0922",  # ढ़ -> ढ
    "\u095e": "\u092b",  # फ़ -> फ
    "\u095f": "\u092f",  # य़ -> य
    "\u093c": "",        # standalone combining nukta
    "\u200d": "",        # ZWJ
    "\u200c": "",        # ZWNJ
})

# Generic English <-> Hindi glossary for Indian government/statistical publications.
# Used ONLY as candidate-matching fallback when English cannot be obtained.
MULTILINGUAL_TERM_EQUIVALENTS: Dict[str, Tuple[str, ...]] = {
    "agricultural statistics at a glance": ("एक नजर में कृषि सांख्यिकी", "कृषि सांख्यिकी एक नजर में"),
    "agricultural statistics": ("कृषि सांख्यिकी", "कृषि आंकड़े", "कृषि आँकड़े"),
    "agricultural": ("कृषि", "कृषिक"),
    "agriculture": ("कृषि",),
    "statistics": ("सांख्यिकी", "आंकड़े", "आँकड़े", "सांख्यिकीय"),
    "statistical": ("सांख्यिकीय", "सांख्यिकी"),
    "at a glance": ("एक नजर में",),
    "annual report": ("वार्षिक रिपोर्ट", "वार्षिक प्रतिवेदन"),
    "annual": ("वार्षिक",),
    "monthly": ("मासिक",),
    "quarterly": ("त्रैमासिक", "तिमाही"),
    "weekly": ("साप्ताहिक",),
    "report": ("रिपोर्ट", "प्रतिवेदन"),
    "reports": ("रिपोर्ट", "रिपोर्टें", "प्रतिवेदन"),
    "bulletin": ("बुलेटिन", "पत्रिका"),
    "publication": ("प्रकाशन",),
    "publications": ("प्रकाशन",),
    "economic survey": ("आर्थिक सर्वेक्षण",),
    "economic": ("आर्थिक",),
    "economy": ("अर्थव्यवस्था",),
    "survey": ("सर्वेक्षण",),
    "budget": ("बजट",),
    "food grain": ("खाद्यान्न", "खाद्य अनाज"),
    "foodgrain": ("खाद्यान्न",),
    "food": ("खाद्य",),
    "crop": ("फसल",),
    "production": ("उत्पादन",),
    "price": ("मूल्य", "कीमत"),
    "prices": ("मूल्य", "कीमतें"),
    "index": ("सूचकांक",),
    "poverty": ("गरीबी", "निर्धनता"),
    "multidimensional": ("बहुआयामी",),
    "national": ("राष्ट्रीय",),
    "india": ("भारत", "भारतीय"),
    "state": ("राज्य",),
    "states": ("राज्यों", "राज्य"),
    "district": ("जिला",),
    "census": ("जनगणना",),
    "population": ("जनसंख्या",),
    "labour": ("श्रम",),
    "employment": ("रोजगार",),
    "health": ("स्वास्थ्य",),
    "education": ("शिक्षा",),
    "trade": ("व्यापार",),
    "finance": ("वित्त",),
    "banking": ("बैंकिंग",),
    "estimates": ("अनुमान",),
    "provisional": ("अनंतिम",),
    "final": ("अंतिम",),
    "revised": ("संशोधित",),
    "handbook": ("हस्तपुस्तिका", "पुस्तिका"),
    "directory": ("निर्देशिका",),
    "farmers": ("किसान", "किसानों"),
    "welfare": ("कल्याण",),
    "ministry": ("मंत्रालय",),
    "department": ("विभाग",),
    "year": ("वर्ष",),
    "english": ("अंग्रेजी",),
    "hindi": ("हिंदी", "हिन्दी"),
}

_STOP_EN = frozenset({
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "and", "or", "by", "with", "from", "as", "is",
})


def normalize_devanagari(text: str) -> str:
    """Fold Devanagari nukta variants and collapse whitespace for stable matching."""
    if not text:
        return ""
    s = str(text).translate(_DEVANAGARI_NUKTA_MAP)
    s = s.replace("हिन्दी", "हिंदी")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_origin_path_key(url: str) -> str:
    """Build normalized origin+path cache key (never assumes whole domain shares language behavior)."""
    parsed = urllib.parse.urlparse((url or "").strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    path = re.sub(r"/+", "/", parsed.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return f"{scheme}://{netloc}{path}"


def preserve_url_query_params(original_url: str, target_url: str) -> Tuple[str, bool]:
    """Preserve non-language query params (e.g. pagination ?page=2) when same path is targeted.

    Does NOT invent language parameters or alter the user's saved Website URL.
    Returns (resulting_url, was_preserved).
    """
    if not original_url or not target_url:
        return target_url, False
    orig = urllib.parse.urlparse(original_url)
    targ = urllib.parse.urlparse(target_url)
    if orig.netloc.lower() != targ.netloc.lower():
        return target_url, False
    orig_path = orig.path.rstrip("/") or "/"
    targ_path = targ.path.rstrip("/") or "/"
    if orig_path != targ_path:
        return target_url, False

    orig_qs = urllib.parse.parse_qs(orig.query, keep_blank_values=True)
    targ_qs = urllib.parse.parse_qs(targ.query, keep_blank_values=True)
    if not orig_qs:
        return target_url, False

    lang_keys = {"lang", "language", "locale", "hl"}
    merged = dict(targ_qs)
    added = False
    for k, vals in orig_qs.items():
        if k.lower() in lang_keys:
            continue
        if k not in merged:
            merged[k] = vals
            added = True

    if not added:
        already_same = all(k.lower() in lang_keys or k in targ_qs for k in orig_qs)
        return target_url, already_same

    new_query = urllib.parse.urlencode(merged, doseq=True)
    new_url = urllib.parse.urlunparse(targ._replace(query=new_query))
    return new_url, True


def _normalize_lang_code(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    s = normalize_devanagari(raw).strip().lower()
    if not s:
        return None
    if s in ("en", "eng", "english", "अंग्रेजी") or s.startswith(("en-", "en_", "english")):
        return "en"
    if s in ("hi", "hin", "hindi", "हिंदी") or s.startswith(("hi-", "hi_", "hindi")):
        return "hi"
    m = re.match(r"^([a-z]{2,3})(?:[-_][a-z0-9]+)?$", s)
    if m:
        return m.group(1)
    return None


def _script_stats(text: str) -> Dict[str, Any]:
    dev = len(DEVANAGARI_REGEX.findall(text or ""))
    lat = len(LATIN_LETTER_REGEX.findall(text or ""))
    total = dev + lat
    if total == 0:
        return {"devanagari": 0, "latin": 0, "total": 0, "dev_ratio": 0.0, "lat_ratio": 0.0, "dominant": "unknown"}
    dev_ratio = dev / total
    lat_ratio = lat / total
    if dev >= 5 and dev_ratio >= 0.70:
        dominant = "hi"
    elif lat >= 5 and lat_ratio >= 0.70:
        dominant = "en"
    elif dev >= 5 and lat >= 5:
        dominant = "mixed"
    elif dev >= 3 and dev > lat:
        dominant = "hi"
    elif lat >= 3 and lat > dev:
        dominant = "en"
    else:
        dominant = "unknown"
    return {
        "devanagari": dev,
        "latin": lat,
        "total": total,
        "dev_ratio": round(dev_ratio, 3),
        "lat_ratio": round(lat_ratio, 3),
        "dominant": dominant,
    }


def _strip_noise_tags(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(["script", "style", "noscript", "svg"]):
        tag.decompose()


def expand_multilingual_terms(target_text: str) -> List[str]:
    """Return normalized Hindi equivalent phrases/tokens for an English target publication title."""
    norm_t = re.sub(r"[^a-z0-9\s]+", " ", (target_text or "").lower())
    norm_t = re.sub(r"\s+", " ", norm_t).strip()
    if not norm_t:
        return []

    equivalents: List[str] = []
    seen: Set[str] = set()

    # Exact / substring multi-word phrase matches first (longest first)
    for en_phrase in sorted(MULTILINGUAL_TERM_EQUIVALENTS.keys(), key=len, reverse=True):
        if " " in en_phrase and re.search(r"\b" + re.escape(en_phrase) + r"\b", norm_t):
            for hi_eq in MULTILINGUAL_TERM_EQUIVALENTS[en_phrase]:
                h = normalize_devanagari(hi_eq)
                if h and h not in seen:
                    seen.add(h)
                    equivalents.append(h)

    # Individual core tokens
    for tok in norm_t.split():
        if tok in _STOP_EN or len(tok) < 2:
            continue
        if tok in MULTILINGUAL_TERM_EQUIVALENTS:
            for hi_eq in MULTILINGUAL_TERM_EQUIVALENTS[tok]:
                h = normalize_devanagari(hi_eq)
                if h and h not in seen:
                    seen.add(h)
                    equivalents.append(h)

    return equivalents


def score_multilingual_match(
    target_publication: str,
    candidate_title: str,
    candidate_url: str = "",
    *,
    publication_keywords: Optional[str] = None,
) -> Tuple[bool, float, str]:
    """Evaluate a Hindi/bilingual candidate against an English configured publication title.

    Never uses custom table_name. Validates English tokens (including URL filename)
    plus known Hindi equivalent phrases/terms. Returns (is_match, confidence, reason).
    """
    t_norm = re.sub(r"[^a-z0-9\s]+", " ", (target_publication or "").lower())
    t_norm = re.sub(r"\s+", " ", t_norm).strip()
    t_core = [w for w in t_norm.split() if len(w) >= 2 and w not in _STOP_EN and not w.isdigit()]

    cand_hi = normalize_devanagari(candidate_title or "")
    url_norm = re.sub(r"[^a-z0-9\s]+", " ", urllib.parse.unquote(candidate_url or "").lower())
    url_compact = re.sub(r"[^a-z0-9]+", "", urllib.parse.unquote(candidate_url or "").lower())

    if not t_core or (not cand_hi and not url_norm):
        return False, 0.0, "Insufficient terms for multilingual matching."

    # Check target years to avoid obvious mismatch only for scoring bonus
    target_years = re.findall(r"\b(?:19|20)\d{2}\b", t_norm)
    cand_years = re.findall(r"\b(?:19|20)\d{2}\b", f"{cand_hi} {url_norm}")

    matched_en_concepts: List[str] = []
    matched_hi_terms: List[str] = []

    # 1. Phrase-level Hindi match
    phrase_hit = False
    for en_phrase in sorted(MULTILINGUAL_TERM_EQUIVALENTS.keys(), key=len, reverse=True):
        if " " not in en_phrase:
            continue
        if re.search(r"\b" + re.escape(en_phrase) + r"\b", t_norm):
            for hi_eq in MULTILINGUAL_TERM_EQUIVALENTS[en_phrase]:
                h = normalize_devanagari(hi_eq)
                if h and h in cand_hi:
                    phrase_hit = True
                    matched_hi_terms.append(h)
                    for w in en_phrase.split():
                        if w in t_core and w not in matched_en_concepts:
                            matched_en_concepts.append(w)

    # 2. Token-level English + Hindi concept coverage
    cand_ascii_low = re.sub(r"[^a-z0-9\s]+", " ", (candidate_title or "").lower())
    for tok in t_core:
        if tok in matched_en_concepts:
            continue
        # Direct token in URL or ASCII portion of title (including concatenated filenames like AgriculturalStatisticsataGlance)
        if (
            re.search(r"\b" + re.escape(tok) + r"\b", cand_ascii_low)
            or re.search(r"\b" + re.escape(tok) + r"\b", url_norm)
            or (len(tok) >= 5 and tok in url_compact)
        ):
            matched_en_concepts.append(tok)
            continue
        # Hindi equivalent token in candidate title
        for hi_eq in MULTILINGUAL_TERM_EQUIVALENTS.get(tok, ()):
            h = normalize_devanagari(hi_eq)
            if h and h in cand_hi:
                matched_en_concepts.append(tok)
                if h not in matched_hi_terms:
                    matched_hi_terms.append(h)
                break

    # 3. Optional configured publication keywords (never table_name)
    kw_hits: List[str] = []
    if publication_keywords:
        for raw_kw in re.split(r"[,;]+", publication_keywords):
            kw = raw_kw.strip().lower()
            if len(kw) < 3:
                continue
            kw_hit = kw in cand_ascii_low or kw in url_norm or (len(kw) >= 5 and kw.replace(" ", "") in url_compact)
            if not kw_hit:
                for hi_eq in expand_multilingual_terms(kw):
                    if hi_eq in cand_hi:
                        kw_hit = True
                        break
            if kw_hit:
                kw_hits.append(kw)

    coverage = len(matched_en_concepts) / max(1, len(t_core))
    year_ok = (not target_years) or any(y in cand_years for y in target_years)

    if (phrase_hit or (coverage >= 0.70 and len(matched_en_concepts) >= 2) or (len(t_core) == 1 and coverage == 1.0)) and year_ok:
        score = min(0.92, 0.74 + 0.14 * coverage + (0.04 if phrase_hit else 0.0) + (0.03 if kw_hits else 0.0))
        parts = []
        if matched_hi_terms:
            parts.append(f"Hindi terms: {', '.join(matched_hi_terms[:4])}")
        if matched_en_concepts:
            parts.append(f"concepts: {', '.join(matched_en_concepts[:5])}")
        if kw_hits:
            parts.append(f"keywords: {', '.join(kw_hits[:3])}")
        return True, round(score, 3), f"Matched via multilingual fallback ({'; '.join(parts)})"

    return False, round(coverage * 0.5, 3), f"Multilingual fallback coverage too low ({len(matched_en_concepts)}/{len(t_core)} concepts matched)."


@dataclass
class LanguageDetectionResult:
    """Outcome of multi-signal language detection on a page or document."""

    language: str  # e.g. "en", "hi", "bilingual", "ta", "unknown"
    method: str  # primary signal method name
    confidence: float
    raw_signal: Optional[str] = None
    page_category: str = "UNKNOWN"  # "EN", "HI", "HI_NAV_EN_TITLES", "EN_NAV_HI_TITLES", "BILINGUAL", "UNKNOWN"
    signals: Dict[str, Any] = field(default_factory=dict)
    detection_duration_ms: int = 0

    @property
    def is_english(self) -> bool:
        """Return True only when the page is sufficiently English (no dominant Hindi nav/titles)."""
        return self.language.lower().startswith("en") and self.page_category in ("EN", "UNKNOWN")


@dataclass
class EnglishSwitchAction:
    """Discovered official mechanism to switch a page to English."""

    action_type: str  # "GET", "POST", "SELECT", "ARIA_OPTION", "CLICK"
    target_url: str
    data: Optional[Dict[str, Any]] = None
    description: str = ""
    selector_hint: Optional[str] = None
    option_selector: Optional[str] = None
    pagination_preserved: bool = True


@dataclass
class LanguageResolutionResult:
    """Outcome of resolving a source or table endpoint to English."""

    status: str  # "ENGLISH", "LANGUAGE_SWITCH_FAILED", "ACCESS_RESTRICTED", "FETCH_FAILED", "SKIPPED_API"
    detected_language: str
    requested_language: str = "en"
    switched: bool = False
    resolved_url: str = ""
    content: Optional[bytes] = None
    response: Optional[requests.Response] = None
    error_message: Optional[str] = None
    http_client: Optional[ProductionHTTPClient] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    page_category: str = "UNKNOWN"
    english_option_found: bool = False
    english_verified: bool = False
    multilingual_fallback_used: bool = False
    detection_duration_ms: int = 0
    switch_duration_ms: int = 0
    pagination_preserved: bool = True

    @property
    def success(self) -> bool:
        """Return True if resolution successfully resulted in a verified English page."""
        return self.status == "ENGLISH"

    @property
    def language_status(self) -> str:
        """Alias for status."""
        return self.status

    @property
    def switch_attempted(self) -> bool:
        """Alias for switched."""
        return self.switched


@dataclass
class CachedLanguagePreference:
    """Verified per-origin+path language preference entry."""

    origin_path: str
    verified_english_url: Optional[str] = None
    action_type: Optional[str] = None
    description: str = ""
    verified_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    selector_hint: Optional[str] = None
    option_selector: Optional[str] = None


class LanguageResolver:
    """Production-grade generic language-aware discovery & English-first resolver."""

    def __init__(self, default_http_client: Optional[ProductionHTTPClient] = None) -> None:
        self.default_http_client = default_http_client
        self.logger = logger
        self._preference_cache: Dict[str, CachedLanguagePreference] = {}
        self._cache_lock = threading.Lock()

    def get_cached_preference(self, url: str) -> Optional[CachedLanguagePreference]:
        key = normalize_origin_path_key(url)
        with self._cache_lock:
            return self._preference_cache.get(key)

    def set_cached_preference(self, url: str, pref: CachedLanguagePreference) -> None:
        key = normalize_origin_path_key(url)
        with self._cache_lock:
            self._preference_cache[key] = pref

    def clear_preference_cache(self) -> None:
        with self._cache_lock:
            self._preference_cache.clear()

    def _collect_signals(
        self,
        html_text: str,
        url: str = "",
        soup: Optional[BeautifulSoup] = None,
        cookies: Optional[Dict[str, str]] = None,
        storage: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Collect all available language signals without returning early."""
        signals: Dict[str, Any] = {
            "html_lang": None,
            "meta_lang": None,
            "url_path_lang": None,
            "url_query_lang": None,
            "dropdown_lang": None,
            "active_selector_lang": None,
            "toggle_link_lang": None,
            "toggle_link_signal": None,
            "cookie_lang": None,
            "storage_lang": None,
            "english_option_present": False,
            "nav_script": {"dominant": "unknown", "devanagari": 0, "latin": 0, "total": 0},
            "listing_script": {"dominant": "unknown", "devanagari": 0, "latin": 0, "total": 0},
            "body_script": {"dominant": "unknown", "devanagari": 0, "latin": 0, "total": 0},
            "title_script": {"dominant": "unknown", "devanagari": 0, "latin": 0, "total": 0},
        }

        if url:
            parsed = urllib.parse.urlparse(url)
            path_lower = parsed.path.lower()
            query_lower = parsed.query.lower()

            if re.search(r"/(?:en|en-in|english)(?:/|$)", path_lower):
                signals["url_path_lang"] = "en"
            elif re.search(r"/(?:hi|hi-in|hindi)(?:/|$)", path_lower):
                signals["url_path_lang"] = "hi"

            if re.search(r"(?:^|[?&])(?:lang|language|locale)=(?:en|en-in|english)(?:&|$)", query_lower):
                signals["url_query_lang"] = "en"
            elif re.search(r"(?:^|[?&])(?:lang|language|locale)=(?:hi|hi-in|hindi)(?:&|$)", query_lower):
                signals["url_query_lang"] = "hi"

        # Cookie & browser storage signals
        if cookies:
            for k, v in cookies.items():
                if any(h in k.lower() for h in LANGUAGE_KEY_HINTS):
                    norm = _normalize_lang_code(str(v))
                    if norm:
                        signals["cookie_lang"] = norm
                        break
                    if k.lower() == "googtrans" and "/hi" in str(v).lower():
                        signals["cookie_lang"] = "hi"
                        break

        if storage:
            for k, v in storage.items():
                if any(h in k.lower() for h in LANGUAGE_KEY_HINTS):
                    norm = _normalize_lang_code(str(v))
                    if norm:
                        signals["storage_lang"] = norm
                        break

        if soup is None:
            return signals

        # HTML lang / xml:lang
        html_tag = soup.find("html")
        if html_tag:
            raw_lang = html_tag.get("lang") or html_tag.get("xml:lang")
            if raw_lang and isinstance(raw_lang, str) and raw_lang.strip():
                signals["html_lang"] = _normalize_lang_code(raw_lang) or raw_lang.strip().lower().split("-")[0]

        # Meta tags
        for meta in soup.find_all("meta"):
            equiv = (meta.get("http-equiv") or "").lower()
            name = (meta.get("name") or "").lower()
            prop = (meta.get("property") or "").lower()
            meta_content = (meta.get("content") or "").strip().lower()
            if equiv in ("content-language", "language") or name in ("content-language", "language") or prop == "og:locale":
                if meta_content:
                    signals["meta_lang"] = _normalize_lang_code(meta_content) or meta_content.split("-")[0].split("_")[0]
                    break

        # Selector / dropdown / active state
        for select in soup.find_all("select"):
            select_id = (select.get("id") or "").lower()
            select_name = (select.get("name") or "").lower()
            select_class = " ".join(select.get("class", [])).lower()
            is_lang_select = any(k in select_id or k in select_name or k in select_class for k in ("lang", "language", "locale"))
            options = select.find_all("option")
            if not is_lang_select and options:
                texts = [normalize_devanagari(opt.get_text(strip=True)).lower() for opt in options]
                if any("english" in t or "अंग्रेजी" in t for t in texts) and any("hindi" in t or "हिंदी" in t for t in texts):
                    is_lang_select = True
            if is_lang_select:
                if any("english" in opt.get_text(strip=True).lower() or (opt.get("value") or "").strip().lower() in ("en", "english", "en-in") for opt in options):
                    signals["english_option_present"] = True
                selected_opt = select.find("option", selected=True) or (options[0] if options else None)
                if selected_opt:
                    opt_code = _normalize_lang_code(selected_opt.get_text(strip=True)) or _normalize_lang_code(selected_opt.get("value") or "")
                    if opt_code:
                        signals["dropdown_lang"] = opt_code

        for elem in soup.find_all(["a", "span", "li", "button"]):
            elem_classes = [c.lower() for c in elem.get("class", [])]
            is_active = any(c in elem_classes for c in ("active", "selected", "current", "active-lang", "curr")) or elem.get("aria-selected") == "true"
            txt = normalize_devanagari(elem.get_text(strip=True)).lower()
            if txt in ("english", "en", "english version", "अंग्रेजी") or (elem.get("data-value") or "").strip().lower() == "en":
                if not is_active:
                    signals["english_option_present"] = True
            if is_active:
                norm_t = _normalize_lang_code(txt)
                if norm_t in ("en", "hi"):
                    signals["active_selector_lang"] = norm_t

        english_links = soup.find_all(["a", "button"], string=re.compile(r"^\s*(?:English|अंग्रेज़ी|अंग्रेजी)\s*$", re.I))
        hindi_links = soup.find_all(["a", "button"], string=re.compile(r"^\s*(?:हिंदी|हिन्दी|Hindi)\s*$", re.I))
        if english_links:
            signals["english_option_present"] = True

        title_tag = soup.find("title")
        title_text = title_tag.get_text(" ", strip=True) if title_tag else ""
        signals["title_script"] = _script_stats(title_text)

        if english_links and not hindi_links and signals["title_script"]["devanagari"] >= 3:
            signals["toggle_link_lang"] = "hi"
            signals["toggle_link_signal"] = "Toggle link 'English' present on page with Hindi title"
        elif hindi_links and not english_links:
            signals["toggle_link_lang"] = "en"
            signals["toggle_link_signal"] = "Toggle link 'Hindi' present on English page"

        # Script analysis: separate Navigation chrome vs. Publication listing vs. overall body
        work_soup = BeautifulSoup(str(soup), "html.parser")
        _strip_noise_tags(work_soup)

        nav_parts: List[str] = []
        for nav_el in work_soup.find_all(["nav", "header", "footer"]):
            nav_parts.append(nav_el.get_text(" ", strip=True))
        for nav_el in work_soup.find_all(attrs={"role": "navigation"}):
            nav_parts.append(nav_el.get_text(" ", strip=True))
        nav_text = " ".join(nav_parts)

        listing_parts: List[str] = []
        for lst_el in work_soup.select("table tbody, .views-row, .publication-item, .document-item, .report-list, ul.reports, ol.reports"):
            listing_parts.append(lst_el.get_text(" ", strip=True))
        if not listing_parts:
            for art_el in work_soup.find_all(["article"]):
                listing_parts.append(art_el.get_text(" ", strip=True))
        listing_text = " ".join(listing_parts)

        body_el = work_soup.find("body") or work_soup
        body_text = body_el.get_text(" ", strip=True)
        # Exclude heading/title fallback for sparse pages
        signals["nav_script"] = _script_stats(nav_text)
        signals["listing_script"] = _script_stats(listing_text)
        signals["body_script"] = _script_stats(f"{title_text} {body_text}".strip())

        return signals

    def detect_language(
        self,
        content: Union[bytes, str],
        url: str = "",
        soup: Optional[BeautifulSoup] = None,
        cookies: Optional[Dict[str, str]] = None,
        storage: Optional[Dict[str, str]] = None,
    ) -> LanguageDetectionResult:
        """Multi-signal language detection distinguishing Hindi/English nav vs. listing content.

        Categories:
          - EN: Sufficiently English
          - HI: Entirely Hindi
          - HI_NAV_EN_TITLES: Hindi navigation with English publication titles
          - EN_NAV_HI_TITLES: English navigation with Hindi publication titles
          - BILINGUAL: Substantial Hindi and English mix
          - UNKNOWN: Insufficient or blank content with no language signal
        """
        t0 = time.perf_counter()
        if isinstance(content, bytes):
            try:
                html_text = content.decode("utf-8")
            except UnicodeDecodeError:
                html_text = content.decode("latin-1", errors="replace")
        else:
            html_text = str(content or "")

        if soup is None and html_text:
            soup = BeautifulSoup(html_text, "html.parser")

        signals = self._collect_signals(html_text, url=url, soup=soup, cookies=cookies, storage=storage)
        nav_dom = signals["nav_script"]["dominant"]
        lst_dom = signals["listing_script"]["dominant"]
        body_dom = signals["body_script"]["dominant"]

        # Helper to finalize with timing
        def _res(lang: str, method: str, conf: float, raw_sig: Optional[str], category: str) -> LanguageDetectionResult:
            return LanguageDetectionResult(
                language=lang,
                method=method,
                confidence=conf,
                raw_signal=raw_sig,
                page_category=category,
                signals=signals,
                detection_duration_ms=int((time.perf_counter() - t0) * 1000),
            )

        # Distinguish mixed nav vs. publication-listing structures first when both exist
        if nav_dom == "hi" and lst_dom == "en":
            return _res("hi", "multi_signal_script", 0.94, "Hindi navigation with English publication titles", "HI_NAV_EN_TITLES")
        if nav_dom == "en" and lst_dom == "hi":
            return _res("hi", "multi_signal_script", 0.94, "English navigation with Hindi publication titles", "EN_NAV_HI_TITLES")

        # Strong metadata / URL / selector signals
        html_lang = signals["html_lang"]
        meta_lang = signals["meta_lang"]
        url_path_lang = signals["url_path_lang"]
        url_query_lang = signals["url_query_lang"]
        dropdown_lang = signals["dropdown_lang"]
        active_lang = signals["active_selector_lang"]
        toggle_lang = signals["toggle_link_lang"]
        storage_lang = signals["storage_lang"]
        cookie_lang = signals["cookie_lang"]

        # Only classify as BILINGUAL when script mix is substantial across both languages
        # and not overridden by an explicit single-language <html lang="hi"> on a tiny snippet with English toggle button
        nav_stats = signals["nav_script"]
        lst_stats = signals["listing_script"]
        body_stats = signals["body_script"]
        is_substantial_bilingual = (
            (nav_dom == "mixed" and nav_stats["devanagari"] >= 10 and nav_stats["latin"] >= 10)
            or (lst_dom == "mixed" and lst_stats["devanagari"] >= 10 and lst_stats["latin"] >= 10)
            or (
                nav_dom == "unknown"
                and lst_dom == "unknown"
                and body_dom == "mixed"
                and body_stats["devanagari"] >= 10
                and body_stats["latin"] >= 10
                and not html_lang
                and not meta_lang
            )
        )
        if is_substantial_bilingual:
            return _res("bilingual", "multi_signal_script", 0.88, "Substantial mix of Hindi and English content", "BILINGUAL")

        # If script clearly shows Hindi despite stale/wrong <html lang="en">, trust rendered content
        if (lst_dom == "hi" or (nav_dom == "hi" and lst_dom == "unknown") or body_dom == "hi") and html_lang == "en":
            cat = "EN_NAV_HI_TITLES" if nav_dom == "en" else "HI"
            return _res("hi", "script_detection", 0.92, "Rendered Hindi content overrides html lang='en'", cat)

        if html_lang:
            if html_lang == "hi":
                return _res("hi", "html_lang", 0.99, html_lang, "HI")
            if html_lang == "en":
                return _res("en", "html_lang", 0.99, html_lang, "EN")
            return _res(html_lang, "html_lang", 0.95, html_lang, html_lang.upper())

        if meta_lang:
            if meta_lang == "hi":
                return _res("hi", "meta_tag", 0.98, meta_lang, "HI")
            if meta_lang == "en":
                return _res("en", "meta_tag", 0.98, meta_lang, "EN")
            return _res(meta_lang, "meta_tag", 0.95, meta_lang, meta_lang.upper())

        if url_path_lang:
            if url_path_lang == "hi" and lst_dom == "en":
                return _res("hi", "url_path", 0.95, urllib.parse.urlparse(url).path.lower(), "HI_NAV_EN_TITLES")
            return _res(url_path_lang, "url_path", 0.95, urllib.parse.urlparse(url).path.lower(), "EN" if url_path_lang == "en" else "HI")

        if url_query_lang:
            return _res(url_query_lang, "url_query", 0.95, urllib.parse.urlparse(url).query.lower(), "EN" if url_query_lang == "en" else "HI")

        if dropdown_lang:
            return _res(dropdown_lang, "dropdown_state", 0.95, dropdown_lang, "EN" if dropdown_lang == "en" else "HI")

        if active_lang:
            return _res(active_lang, "active_selector", 0.92, f"Active element: {active_lang}", "EN" if active_lang == "en" else "HI")

        if toggle_lang:
            return _res(toggle_lang, "toggle_link_heuristic", 0.90, signals["toggle_link_signal"], "EN" if toggle_lang == "en" else "HI")

        if storage_lang in ("hi", "en") and (body_dom == "unknown" or storage_lang == body_dom):
            return _res(storage_lang, "browser_storage", 0.85, f"storage={storage_lang}", "EN" if storage_lang == "en" else "HI")

        if cookie_lang in ("hi", "en") and (body_dom == "unknown" or cookie_lang == body_dom):
            return _res(cookie_lang, "cookie_signal", 0.85, f"cookie={cookie_lang}", "EN" if cookie_lang == "en" else "HI")

        if body_dom == "hi" or lst_dom == "hi" or nav_dom == "hi":
            cat = "HI"
            if nav_dom == "en" and lst_dom == "hi":
                cat = "EN_NAV_HI_TITLES"
            elif nav_dom == "hi" and lst_dom == "en":
                cat = "HI_NAV_EN_TITLES"
            return _res(
                "hi",
                "script_detection",
                0.90,
                f"Devanagari characters ({signals['body_script']['devanagari']}) dominant",
                cat,
            )

        if body_dom == "en" or signals["body_script"]["latin"] >= 5:
            return _res("en", "default_latin", 0.78, "Latin script dominant", "EN")

        return _res("unknown", "unknown", 0.0, "No conclusive language signals found", "UNKNOWN")

    def find_english_selector(
        self,
        content: Union[bytes, str],
        current_url: str,
        soup: Optional[BeautifulSoup] = None,
    ) -> Optional[EnglishSwitchAction]:
        """Discover the website's own official English selector mechanism.

        Supports ONLY actual discovered mechanisms on the page:
        A. Direct links/buttons ("English", "English Version", "EN", "अंग्रेज़ी", hreflang="en", aria-label, title)
        B. Dropdown (<select>) with an English option (URL value, form submit, or discovered query param)
        C. Custom ARIA / combobox language menu ([role="combobox"] / [aria-controls] with English option)
        D. HTML <link rel="alternate" hreflang="en">

        Does NOT guess URL patterns like /en or ?lang=en. Preserves pagination query parameters
        when targeting the same path.
        """
        if isinstance(content, bytes):
            try:
                html_text = content.decode("utf-8")
            except UnicodeDecodeError:
                html_text = content.decode("latin-1", errors="replace")
        else:
            html_text = str(content or "")

        if soup is None and html_text:
            soup = BeautifulSoup(html_text, "html.parser")

        if soup is None:
            return None

        # Priority 1: Direct link / button with English text or attributes
        for a in soup.find_all(["a", "button"]):
            text = normalize_devanagari(a.get_text(strip=True))
            clean_text = text.strip()
            href = (a.get("href") or "").strip()
            data_url = (a.get("data-url") or a.get("data-href") or "").strip()
            target_href = href or data_url

            is_english_text = bool(
                clean_text.lower() in ("english", "en", "english version", "eng", "अंग्रेजी")
                or re.match(r"^(?:\|\s*)?(?:English|अंग्रेजी)(?:\s*\|)?$", clean_text, re.I)
            )
            hreflang = (a.get("hreflang") or "").strip().lower()
            aria_label = normalize_devanagari((a.get("aria-label") or "").strip()).lower()
            title = normalize_devanagari((a.get("title") or "").strip()).lower()

            is_attr_match = bool(
                hreflang.startswith("en")
                or ("english" in aria_label and "hindi" not in aria_label)
                or ("english" in title and "hindi" not in title)
            )

            if is_english_text or is_attr_match:
                if target_href and not target_href.startswith("javascript:") and target_href != "#":
                    raw_target = urllib.parse.urljoin(current_url, target_href)
                    target_url, preserved = preserve_url_query_params(current_url, raw_target)
                    return EnglishSwitchAction(
                        action_type="GET",
                        target_url=target_url,
                        description=f"Link '{clean_text or aria_label or title}' -> {target_url}",
                        pagination_preserved=preserved,
                    )
                if target_href.startswith("javascript:"):
                    m = re.search(r"""(?:location\.href|window\.location|navigate)\s*=\s*['"]([^'"]+)['"]""", target_href)
                    if m:
                        raw_target = urllib.parse.urljoin(current_url, m.group(1))
                        target_url, preserved = preserve_url_query_params(current_url, raw_target)
                        return EnglishSwitchAction(
                            action_type="GET",
                            target_url=target_url,
                            description=f"JavaScript link -> {target_url}",
                            pagination_preserved=preserved,
                        )
                if a.name == "button":
                    sel_id = a.get("id")
                    hint = f"#{sel_id}" if sel_id else None
                    return EnglishSwitchAction(
                        action_type="CLICK",
                        target_url=current_url,
                        description=f"Button '{clean_text or aria_label or title}'",
                        selector_hint=hint,
                    )

        # Priority 2: Dropdown / form selector (<select>)
        for select in soup.find_all("select"):
            for opt in select.find_all("option"):
                opt_text = normalize_devanagari(opt.get_text(strip=True)).lower()
                opt_val = (opt.get("value") or "").strip()

                if "english" in opt_text or "अंग्रेजी" in opt_text or opt_val.lower() in ("en", "english", "en-in"):
                    if opt_val.startswith(("/", "http://", "https://")) or opt_val.endswith((".html", ".php")):
                        raw_target = urllib.parse.urljoin(current_url, opt_val)
                        target_url, preserved = preserve_url_query_params(current_url, raw_target)
                        return EnglishSwitchAction(
                            action_type="GET",
                            target_url=target_url,
                            description=f"Dropdown option URL -> {target_url}",
                            pagination_preserved=preserved,
                        )

                    form = select.find_parent("form")
                    if form:
                        action = form.get("action", "")
                        method = (form.get("method") or "GET").upper()
                        form_url = urllib.parse.urljoin(current_url, action) if action else current_url
                        form_data: Dict[str, Any] = {}
                        for inp in form.find_all("input"):
                            inp_name = inp.get("name")
                            if inp_name:
                                form_data[inp_name] = inp.get("value", "")
                        select_name = select.get("name") or "lang"
                        form_data[select_name] = opt_val
                        return EnglishSwitchAction(
                            action_type=method,
                            target_url=form_url,
                            data=form_data,
                            description=f"Dropdown form submission ({method}) -> {form_url}",
                            pagination_preserved=True,
                        )

                    select_name = select.get("name") or ""
                    if select_name:
                        parsed = urllib.parse.urlparse(current_url)
                        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                        qs[select_name] = [opt_val or "en"]
                        new_query = urllib.parse.urlencode(qs, doseq=True)
                        target_url = urllib.parse.urlunparse(parsed._replace(query=new_query))
                        return EnglishSwitchAction(
                            action_type="GET",
                            target_url=target_url,
                            description=f"Dropdown query param {select_name}={opt_val} -> {target_url}",
                            pagination_preserved=True,
                        )

        # Priority 3: Custom ARIA / widget language combobox (e.g., Bhashini or custom menu)
        for combo in soup.find_all(attrs={"aria-controls": True}):
            controls_id = (combo.get("aria-controls") or "").strip()
            aria_label = normalize_devanagari(combo.get("aria-label") or "").lower()
            combo_cls = " ".join(combo.get("class", [])).lower()
            if not controls_id:
                continue
            looks_like_lang = any(
                k in aria_label or k in combo_cls or k in controls_id.lower()
                for k in ("lang", "language", "locale", "bhashini", "भाषा", "translate", "अनुवाद")
            )
            if not looks_like_lang:
                continue
            menu = soup.find(id=controls_id)
            if not menu:
                continue
            for opt in menu.find_all(["li", "a", "button", "div", "span"]):
                dval = (opt.get("data-value") or opt.get("data-lang") or "").strip().lower()
                otxt = normalize_devanagari(opt.get_text(strip=True)).lower()
                if dval in ("en", "en-in", "english") or otxt in ("english", "en", "अंग्रेजी"):
                    opt_sel = f"#{controls_id} [data-value='{dval}']" if dval else f"#{controls_id} :text-matches('^English$', 'i')"
                    combo_sel = f"[aria-controls='{controls_id}']"
                    return EnglishSwitchAction(
                        action_type="ARIA_OPTION",
                        target_url=current_url,
                        description=f"ARIA language combobox '{controls_id}' -> English",
                        selector_hint=combo_sel,
                        option_selector=opt_sel,
                        pagination_preserved=True,
                    )

        # Priority 4: HTML <link rel="alternate" hreflang="en" href="...">
        for link in soup.find_all("link"):
            rel = link.get("rel")
            if isinstance(rel, list):
                rel = " ".join(rel)
            rel_str = str(rel or "").lower()
            hreflang_str = str(link.get("hreflang") or "").strip().lower()
            if "alternate" in rel_str and hreflang_str.startswith("en"):
                alt_href = link.get("href")
                if alt_href:
                    raw_target = urllib.parse.urljoin(current_url, alt_href)
                    target_url, preserved = preserve_url_query_params(current_url, raw_target)
                    return EnglishSwitchAction(
                        action_type="GET",
                        target_url=target_url,
                        description=f"Alternate link hreflang='en' -> {target_url}",
                        pagination_preserved=preserved,
                    )

        # NOTE: Deliberately NO blind URL-pattern guessing (/hi/ -> /en/, ?lang=hi -> ?lang=en).
        return None

    def verify_english(
        self,
        content: Union[bytes, str],
        url: str = "",
        soup: Optional[BeautifulSoup] = None,
        previous_lang: Optional[str] = None,
        cookies: Optional[Dict[str, str]] = None,
        storage: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, str]:
        """Verify that English is genuinely the active language after a switch attempt."""
        detection = self.detect_language(content, url=url, soup=soup, cookies=cookies, storage=storage)
        if detection.is_english and detection.page_category == "EN":
            return True, detection.method

        if previous_lang and previous_lang != "en" and detection.page_category == "EN":
            return True, f"language_changed_from_{previous_lang}_to_en"

        return False, f"language_remains_{detection.language}_{detection.page_category}"

    def _build_diagnostics(
        self,
        *,
        status: str,
        detection: LanguageDetectionResult,
        source_url: str,
        resolved_url: str,
        english_option_found: bool,
        switch_attempted: bool,
        english_verified: bool,
        multilingual_fallback_used: bool = False,
        switch_duration_ms: int = 0,
        switch_action: Optional[str] = None,
        pagination_preserved: bool = True,
        reason: Optional[str] = None,
        acquisition_method: str = "SCRAPER",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        diag: Dict[str, Any] = {
            "status": status,
            "detected_language": detection.language,
            "page_category": detection.page_category,
            "detection_method": detection.method,
            "detection_duration_ms": detection.detection_duration_ms,
            "english_option_found": english_option_found,
            "switch_attempted": switch_attempted,
            "english_verified": english_verified,
            "multilingual_fallback_used": multilingual_fallback_used,
            "switch_duration_ms": switch_duration_ms,
            "switch_action": switch_action,
            "pagination_preserved": pagination_preserved,
            "source_url": source_url,
            "resolved_url": resolved_url,
            "requested_language": "en",
            "signals": detection.signals,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "acquisition_method": acquisition_method,
        }
        if reason:
            diag["reason"] = reason
        if extra:
            diag.update(extra)
        return diag

    def resolve_page_to_english(
        self,
        page: Any,
        url: str = "",
        *,
        preferred_language: str = "English",
        already_attempted: bool = False,
        wait_timeout_ms: int = 6000,
    ) -> LanguageResolutionResult:
        """Detect language and attempt official English switching on a live Playwright page.

        Guarantees:
        - Never throws (isolated exception handling so remaining discovery continues).
        - Uses ONLY the website's own actual selector (never guesses /en or ?lang=en).
        - Preserves original URL path and pagination query parameters.
        - Never switches repeatedly within the same discovery attempt.
        - Records detection/switch timings and full diagnostics.
        """
        current_url = url or getattr(page, "url", "") or ""
        pref_clean = (preferred_language or "English").strip().lower()
        if pref_clean not in ("english", "en"):
            det = LanguageDetectionResult(language="en", method="configured_non_english", confidence=1.0, page_category="EN")
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language="en",
                requested_language=preferred_language,
                resolved_url=current_url,
                page_category="EN",
                english_verified=True,
                diagnostics=self._build_diagnostics(
                    status="verified",
                    detection=det,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=False,
                    switch_attempted=False,
                    english_verified=True,
                    acquisition_method="PLAYWRIGHT",
                    reason="Non-English preferred_language configured",
                ),
            )

        # Read rendered HTML, cookies, and browser storage safely
        html_content = ""
        storage_dict: Dict[str, str] = {}
        cookies_dict: Dict[str, str] = {}
        try:
            html_content = page.content() or ""
        except Exception as exc:
            det = LanguageDetectionResult(language="unknown", method="read_failed", confidence=0.0, page_category="UNKNOWN")
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language="unknown",
                resolved_url=current_url,
                page_category="UNKNOWN",
                error_message=f"LANGUAGE_SWITCH_FAILED: Could not read rendered page content: {exc}",
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=det,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=False,
                    switch_attempted=False,
                    english_verified=False,
                    acquisition_method="PLAYWRIGHT",
                    reason=str(exc),
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

        try:
            storage_dict = page.evaluate(
                """() => {
                    const out = {};
                    try {
                        for (let i = 0; i < localStorage.length; i++) {
                            const k = localStorage.key(i);
                            if (k && k.length < 64) out[k] = String(localStorage.getItem(k) || '').slice(0, 64);
                        }
                    } catch (e) {}
                    try {
                        for (let i = 0; i < sessionStorage.length; i++) {
                            const k = sessionStorage.key(i);
                            if (k && k.length < 64 && !(k in out)) out[k] = String(sessionStorage.getItem(k) || '').slice(0, 64);
                        }
                    } catch (e) {}
                    return out;
                }"""
            ) or {}
        except Exception:
            storage_dict = {}

        try:
            ctx = getattr(page, "context", None)
            if ctx is not None:
                for c in ctx.cookies() or []:
                    if isinstance(c, dict) and c.get("name"):
                        cookies_dict[str(c["name"])] = str(c.get("value") or "")
        except Exception:
            cookies_dict = {}

        detection = self.detect_language(
            html_content,
            url=current_url,
            cookies=cookies_dict,
            storage=storage_dict,
        )

        # Already English!
        if detection.is_english and detection.page_category == "EN":
            self.set_cached_preference(
                current_url,
                CachedLanguagePreference(
                    origin_path=normalize_origin_path_key(current_url),
                    verified_english_url=current_url,
                    action_type="NONE",
                    description="Already English",
                ),
            )
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language="en",
                requested_language="en",
                switched=False,
                resolved_url=current_url,
                content=html_content.encode("utf-8", errors="replace"),
                page_category=detection.page_category,
                english_option_found=bool(detection.signals.get("english_option_present")),
                english_verified=True,
                detection_duration_ms=detection.detection_duration_ms,
                diagnostics=self._build_diagnostics(
                    status="verified",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=bool(detection.signals.get("english_option_present")),
                    switch_attempted=False,
                    english_verified=True,
                    acquisition_method="PLAYWRIGHT",
                ),
            )

        # Avoid repeatedly switching languages in the same attempt
        if already_attempted:
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=detection.language,
                requested_language="en",
                switched=False,
                resolved_url=current_url,
                content=html_content.encode("utf-8", errors="replace"),
                page_category=detection.page_category,
                english_option_found=bool(detection.signals.get("english_option_present")),
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                error_message="LANGUAGE_SWITCH_FAILED: Language switch already attempted for this discovery run.",
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=bool(detection.signals.get("english_option_present")),
                    switch_attempted=False,
                    english_verified=False,
                    acquisition_method="PLAYWRIGHT",
                    reason="Already attempted language switch in current attempt",
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

        action = self.find_english_selector(html_content, current_url=current_url)
        if action is None:
            err_msg = (
                f"LANGUAGE_SWITCH_FAILED: Page at {current_url} detected as '{detection.language}' "
                f"({detection.page_category}), but no official English language selector was found."
            )
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=detection.language,
                requested_language="en",
                switched=False,
                resolved_url=current_url,
                content=html_content.encode("utf-8", errors="replace"),
                page_category=detection.page_category,
                english_option_found=False,
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                error_message=err_msg,
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=False,
                    switch_attempted=False,
                    english_verified=False,
                    acquisition_method="PLAYWRIGHT",
                    reason="No English language selector found on page",
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

        # Execute the discovered official English mechanism
        sw_t0 = time.perf_counter()
        pagination_ok = action.pagination_preserved
        try:
            if action.action_type == "ARIA_OPTION" and action.selector_hint and action.option_selector:
                # Open combobox dropdown if option is not currently visible
                opt_loc = page.locator(action.option_selector).first
                try:
                    is_vis = opt_loc.is_visible()
                except Exception:
                    is_vis = False
                if not is_vis:
                    page.locator(action.selector_hint).first.click(timeout=wait_timeout_ms)
                    time.sleep(0.3)
                opt_loc.click(timeout=wait_timeout_ms)
            elif action.action_type == "GET":
                page.goto(action.target_url, timeout=max(wait_timeout_ms, 15000), wait_until="domcontentloaded")
            elif action.action_type == "CLICK" and action.selector_hint:
                page.locator(action.selector_hint).first.click(timeout=wait_timeout_ms)
            elif action.action_type == "POST" and action.data:
                # Attempt select change in DOM if a matching <select> exists
                for k, v in action.data.items():
                    sel_loc = page.locator(f"select[name='{k}']").first
                    if sel_loc.count() > 0:
                        sel_loc.select_option(value=str(v), timeout=wait_timeout_ms)
                        break
            try:
                page.wait_for_load_state("networkidle", timeout=min(wait_timeout_ms, 5000))
            except Exception:
                pass
            time.sleep(0.8)

            # Check if site navigation dropped original pagination query params on same path
            after_url = getattr(page, "url", "") or current_url
            preserved_url, preserved = preserve_url_query_params(current_url, after_url)
            if preserved_url != after_url:
                page.goto(preserved_url, timeout=max(wait_timeout_ms, 15000), wait_until="domcontentloaded")
                try:
                    page.wait_for_load_state("networkidle", timeout=min(wait_timeout_ms, 4000))
                except Exception:
                    pass
                after_url = getattr(page, "url", "") or preserved_url
            pagination_ok = preserved

            new_html = page.content() or ""
            try:
                storage_after = page.evaluate(
                    """() => {
                        const out = {};
                        try {
                            for (let i = 0; i < localStorage.length; i++) {
                                const k = localStorage.key(i);
                                if (k && k.length < 64) out[k] = String(localStorage.getItem(k) || '').slice(0, 64);
                            }
                        } catch (e) {}
                        return out;
                    }"""
                ) or {}
            except Exception:
                storage_after = {}
            cookies_after: Dict[str, str] = {}
            try:
                ctx = getattr(page, "context", None)
                if ctx is not None:
                    for c in ctx.cookies() or []:
                        if isinstance(c, dict) and c.get("name"):
                            cookies_after[str(c["name"])] = str(c.get("value") or "")
            except Exception:
                pass

            switch_ms = int((time.perf_counter() - sw_t0) * 1000)
            verified, verify_method = self.verify_english(
                new_html,
                url=after_url,
                previous_lang=detection.language,
                cookies=cookies_after,
                storage=storage_after,
            )
            post_det = self.detect_language(new_html, url=after_url, cookies=cookies_after, storage=storage_after)

            if verified:
                self.set_cached_preference(
                    current_url,
                    CachedLanguagePreference(
                        origin_path=normalize_origin_path_key(current_url),
                        verified_english_url=after_url,
                        action_type=action.action_type,
                        description=action.description,
                        selector_hint=action.selector_hint,
                        option_selector=action.option_selector,
                    ),
                )
                return LanguageResolutionResult(
                    status="ENGLISH",
                    detected_language=detection.language,
                    requested_language="en",
                    switched=True,
                    resolved_url=after_url,
                    content=new_html.encode("utf-8", errors="replace"),
                    page_category=post_det.page_category,
                    english_option_found=True,
                    english_verified=True,
                    detection_duration_ms=detection.detection_duration_ms,
                    switch_duration_ms=switch_ms,
                    pagination_preserved=pagination_ok,
                    diagnostics=self._build_diagnostics(
                        status="verified",
                        detection=post_det,
                        source_url=current_url,
                        resolved_url=after_url,
                        english_option_found=True,
                        switch_attempted=True,
                        english_verified=True,
                        switch_duration_ms=switch_ms,
                        switch_action=action.description,
                        pagination_preserved=pagination_ok,
                        acquisition_method="PLAYWRIGHT",
                        extra={"previous_language": detection.language, "previous_category": detection.page_category, "verification_method": verify_method},
                    ),
                )

            err_msg = (
                f"LANGUAGE_SWITCH_FAILED: Attempted '{action.description}' on {current_url}, "
                f"but rendered page remains '{post_det.language}' ({post_det.page_category})."
            )
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=post_det.language,
                requested_language="en",
                switched=True,
                resolved_url=after_url,
                content=new_html.encode("utf-8", errors="replace"),
                page_category=post_det.page_category,
                english_option_found=True,
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                switch_duration_ms=switch_ms,
                pagination_preserved=pagination_ok,
                error_message=err_msg,
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=post_det,
                    source_url=current_url,
                    resolved_url=after_url,
                    english_option_found=True,
                    switch_attempted=True,
                    english_verified=False,
                    switch_duration_ms=switch_ms,
                    switch_action=action.description,
                    pagination_preserved=pagination_ok,
                    acquisition_method="PLAYWRIGHT",
                    reason="English verification failed after browser language switch",
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED", "previous_language": detection.language},
                ),
            )
        except Exception as exc:
            switch_ms = int((time.perf_counter() - sw_t0) * 1000)
            err_msg = f"LANGUAGE_SWITCH_FAILED: Browser language switch via '{action.description}' failed: {exc}"
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=detection.language,
                requested_language="en",
                switched=True,
                resolved_url=current_url,
                content=html_content.encode("utf-8", errors="replace"),
                page_category=detection.page_category,
                english_option_found=True,
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                switch_duration_ms=switch_ms,
                pagination_preserved=pagination_ok,
                error_message=err_msg,
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=True,
                    switch_attempted=True,
                    english_verified=False,
                    switch_duration_ms=switch_ms,
                    switch_action=action.description,
                    pagination_preserved=pagination_ok,
                    acquisition_method="PLAYWRIGHT",
                    reason=str(exc),
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

    def resolve_to_english(
        self,
        url: str,
        initial_content: Optional[bytes] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        preferred_language: str = "English",
        language_handling: str = "AUTO",
        source: Optional[Any] = None,
        table: Optional[Any] = None,
        timeout: Optional[float] = None,
    ) -> LanguageResolutionResult:
        """Resolve an HTTP website endpoint to English prior to Document/Web extraction."""
        host = urllib.parse.urlparse(url).netloc or "unknown"
        pref_clean = (preferred_language or "English").strip().lower()
        if pref_clean not in ("english", "en"):
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language="en",
                requested_language=preferred_language,
                switched=False,
                resolved_url=url,
                content=initial_content,
                page_category="EN",
                english_verified=True,
                diagnostics={"note": "Non-English preferred_language configured", "english_verified": True, "switch_attempted": False, "english_option_found": False, "multilingual_fallback_used": False},
            )

        url_lower = url.lower().split("?")[0]
        if url_lower.endswith((".pdf", ".xlsx", ".xls", ".csv", ".zip")):
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language="en",
                requested_language="en",
                switched=False,
                resolved_url=url,
                content=initial_content,
                page_category="EN",
                english_verified=True,
                diagnostics={"note": "Direct binary document URL", "english_verified": True, "switch_attempted": False, "english_option_found": False, "multilingual_fallback_used": False},
            )

        client = http_client or self.default_http_client or ProductionHTTPClient(
            connect_timeout=getattr(settings, "http_connect_timeout", 10.0),
            read_timeout=float(getattr(settings, "request_timeout", 30)),
            total_timeout=getattr(settings, "http_total_timeout", 40.0),
            max_retries=getattr(settings, "max_retries", 3),
            verify_ssl=True,
        )

        content = initial_content
        current_url = url
        resp: Optional[requests.Response] = None

        if content is None or len(content) == 0:
            url_detection = self.detect_language(b"", url=url)
            if url_detection.is_english and url_detection.method in ("url_path", "url_query"):
                return LanguageResolutionResult(
                    status="ENGLISH",
                    detected_language="en",
                    requested_language="en",
                    switched=False,
                    resolved_url=url,
                    content=None,
                    http_client=client,
                    page_category=url_detection.page_category,
                    english_verified=True,
                    detection_duration_ms=url_detection.detection_duration_ms,
                    diagnostics=self._build_diagnostics(
                        status="verified",
                        detection=url_detection,
                        source_url=url,
                        resolved_url=url,
                        english_option_found=False,
                        switch_attempted=False,
                        english_verified=True,
                    ),
                )
            try:
                resp = client.get(url, timeout=timeout)
                content = resp.content
                current_url = resp.url
            except AccessDeniedError as ad_exc:
                err_msg = f"ACCESS_RESTRICTED: HTTP 403 Forbidden for {url}: {ad_exc}"
                logger.warning("Failure: source=%s status=failed failure_type=ACCESS_RESTRICTED reason=%s", host, err_msg)
                return LanguageResolutionResult(
                    status="ACCESS_RESTRICTED",
                    detected_language="unknown",
                    requested_language="en",
                    resolved_url=url,
                    response=getattr(ad_exc, "response", None),
                    error_message=err_msg,
                    http_client=client,
                    diagnostics={
                        "status": "failed",
                        "failure_type": "ACCESS_RESTRICTED",
                        "classification": "ACCESS_RESTRICTED",
                        "http_status": getattr(ad_exc, "status_code", 403) or 403,
                        "detected_language": "unknown",
                        "requested_language": "en",
                        "english_option_found": False,
                        "switch_attempted": False,
                        "english_verified": False,
                        "multilingual_fallback_used": False,
                        "source_url": url,
                        "url": url,
                        "reason": str(ad_exc),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "acquisition_method": "SCRAPER",
                    },
                )
            except Exception as exc:
                err_msg = f"Failed to open source URL {url}: {exc}"
                logger.warning("Failure: source=%s status=failed failure_type=FETCH_FAILED reason=%s", host, err_msg)
                return LanguageResolutionResult(
                    status="FETCH_FAILED",
                    detected_language="unknown",
                    requested_language="en",
                    resolved_url=url,
                    error_message=err_msg,
                    http_client=client,
                    diagnostics={
                        "status": "failed",
                        "failure_type": "FETCH_FAILED",
                        "detected_language": "unknown",
                        "requested_language": "en",
                        "english_option_found": False,
                        "switch_attempted": False,
                        "english_verified": False,
                        "multilingual_fallback_used": False,
                        "source_url": url,
                        "reason": f"Connection error: {exc}",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "acquisition_method": "SCRAPER",
                    },
                )

        if resp is not None:
            c_type = (resp.headers.get("Content-Type") or "").lower()
            if "application/pdf" in c_type or content.startswith(b"%PDF-") or "spreadsheet" in c_type:
                return LanguageResolutionResult(
                    status="ENGLISH",
                    detected_language="en",
                    requested_language="en",
                    switched=False,
                    resolved_url=current_url,
                    content=content,
                    response=resp,
                    http_client=client,
                    page_category="EN",
                    english_verified=True,
                )

        cookies_dict: Dict[str, str] = {}
        try:
            sess = getattr(client, "session", None)
            if sess is not None and hasattr(sess, "cookies"):
                for k, v in sess.cookies.get_dict().items():
                    cookies_dict[str(k)] = str(v)
        except Exception:
            cookies_dict = {}

        detection = self.detect_language(content, url=current_url, cookies=cookies_dict)
        logger.info(
            "Language check: source=%s detected_language=%s category=%s preferred_language=en",
            host,
            detection.language,
            detection.page_category,
        )

        if detection.is_english and detection.page_category == "EN":
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language="en",
                requested_language="en",
                switched=False,
                resolved_url=current_url,
                content=content,
                response=resp,
                http_client=client,
                page_category=detection.page_category,
                english_option_found=bool(detection.signals.get("english_option_present")),
                english_verified=True,
                detection_duration_ms=detection.detection_duration_ms,
                diagnostics=self._build_diagnostics(
                    status="verified",
                    detection=detection,
                    source_url=url,
                    resolved_url=current_url,
                    english_option_found=bool(detection.signals.get("english_option_present")),
                    switch_attempted=False,
                    english_verified=True,
                ),
            )

        action = self.find_english_selector(content, current_url=current_url)
        if action is None or action.action_type in ("ARIA_OPTION", "CLICK"):
            reason = (
                "No English language selector found on page"
                if action is None
                else f"Interactive browser required for language control: {action.description}"
            )
            err_msg = (
                f"LANGUAGE_SWITCH_FAILED: Website at {current_url} is in '{detection.language}' "
                f"({detection.page_category}), {reason}."
            )
            logger.warning("Failure: source=%s status=failed failure_type=LANGUAGE_SWITCH_FAILED reason=%s", host, err_msg)
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=detection.language,
                requested_language="en",
                switched=False,
                resolved_url=current_url,
                content=content,
                response=resp,
                error_message=err_msg,
                http_client=client,
                page_category=detection.page_category,
                english_option_found=action is not None,
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=action is not None,
                    switch_attempted=False,
                    english_verified=False,
                    switch_action=action.description if action else None,
                    reason=reason,
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

        sw_t0 = time.perf_counter()
        try:
            if action.action_type == "POST":
                switch_resp = client.post(action.target_url, data=action.data, timeout=timeout)
            else:
                switch_resp = client.get(action.target_url, params=action.data, timeout=timeout)
            switch_ms = int((time.perf_counter() - sw_t0) * 1000)

            if switch_resp.status_code != 200:
                err_msg = f"LANGUAGE_SWITCH_FAILED: HTTP {switch_resp.status_code} received when switching language via {action.description}."
                return LanguageResolutionResult(
                    status="LANGUAGE_SWITCH_FAILED",
                    detected_language=detection.language,
                    requested_language="en",
                    switched=True,
                    resolved_url=switch_resp.url,
                    content=switch_resp.content,
                    response=switch_resp,
                    error_message=err_msg,
                    http_client=client,
                    page_category=detection.page_category,
                    english_option_found=True,
                    english_verified=False,
                    detection_duration_ms=detection.detection_duration_ms,
                    switch_duration_ms=switch_ms,
                    pagination_preserved=action.pagination_preserved,
                    diagnostics=self._build_diagnostics(
                        status="failed",
                        detection=detection,
                        source_url=current_url,
                        resolved_url=switch_resp.url,
                        english_option_found=True,
                        switch_attempted=True,
                        english_verified=False,
                        switch_duration_ms=switch_ms,
                        switch_action=action.description,
                        pagination_preserved=action.pagination_preserved,
                        reason=f"HTTP {switch_resp.status_code} on switch request",
                        extra={"failure_type": "LANGUAGE_SWITCH_FAILED", "http_status": switch_resp.status_code},
                    ),
                )

            new_url = switch_resp.url
            new_content = switch_resp.content
        except Exception as exc:
            switch_ms = int((time.perf_counter() - sw_t0) * 1000)
            err_msg = f"LANGUAGE_SWITCH_FAILED: Request failed during language switch via {action.description}: {exc}"
            return LanguageResolutionResult(
                status="LANGUAGE_SWITCH_FAILED",
                detected_language=detection.language,
                requested_language="en",
                switched=True,
                resolved_url=current_url,
                content=content,
                response=resp,
                error_message=err_msg,
                http_client=client,
                page_category=detection.page_category,
                english_option_found=True,
                english_verified=False,
                detection_duration_ms=detection.detection_duration_ms,
                switch_duration_ms=switch_ms,
                pagination_preserved=action.pagination_preserved,
                diagnostics=self._build_diagnostics(
                    status="failed",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=current_url,
                    english_option_found=True,
                    switch_attempted=True,
                    english_verified=False,
                    switch_duration_ms=switch_ms,
                    switch_action=action.description,
                    pagination_preserved=action.pagination_preserved,
                    reason=str(exc),
                    extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
                ),
            )

        is_verified, verify_method = self.verify_english(new_content, url=new_url, previous_lang=detection.language)
        if is_verified:
            self.set_cached_preference(
                current_url,
                CachedLanguagePreference(
                    origin_path=normalize_origin_path_key(current_url),
                    verified_english_url=new_url,
                    action_type=action.action_type,
                    description=action.description,
                ),
            )
            return LanguageResolutionResult(
                status="ENGLISH",
                detected_language=detection.language,
                requested_language="en",
                switched=True,
                resolved_url=new_url,
                content=new_content,
                response=switch_resp,
                http_client=client,
                page_category="EN",
                english_option_found=True,
                english_verified=True,
                detection_duration_ms=detection.detection_duration_ms,
                switch_duration_ms=switch_ms,
                pagination_preserved=action.pagination_preserved,
                diagnostics=self._build_diagnostics(
                    status="verified",
                    detection=detection,
                    source_url=current_url,
                    resolved_url=new_url,
                    english_option_found=True,
                    switch_attempted=True,
                    english_verified=True,
                    switch_duration_ms=switch_ms,
                    switch_action=action.description,
                    pagination_preserved=action.pagination_preserved,
                    extra={"previous_language": detection.language, "verification_method": verify_method},
                ),
            )

        post_detect = self.detect_language(new_content, url=new_url)
        err_msg = (
            f"LANGUAGE_SWITCH_FAILED: Switched to {new_url} via {action.description}, "
            f"but page remains in '{post_detect.language}' ({post_detect.page_category})."
        )
        return LanguageResolutionResult(
            status="LANGUAGE_SWITCH_FAILED",
            detected_language=post_detect.language,
            requested_language="en",
            switched=True,
            resolved_url=new_url,
            content=new_content,
            response=switch_resp,
            error_message=err_msg,
            http_client=client,
            page_category=post_detect.page_category,
            english_option_found=True,
            english_verified=False,
            detection_duration_ms=detection.detection_duration_ms,
            switch_duration_ms=switch_ms,
            pagination_preserved=action.pagination_preserved,
            diagnostics=self._build_diagnostics(
                status="failed",
                detection=post_detect,
                source_url=current_url,
                resolved_url=new_url,
                english_option_found=True,
                switch_attempted=True,
                english_verified=False,
                switch_duration_ms=switch_ms,
                switch_action=action.description,
                pagination_preserved=action.pagination_preserved,
                reason="English verification failed after language switch",
                extra={"failure_type": "LANGUAGE_SWITCH_FAILED"},
            ),
        )

    def ensure_english_language(
        self,
        url: str,
        initial_content: Optional[bytes] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        preferred_language: str = "English",
        language_handling: str = "AUTO",
        source: Optional[Any] = None,
        table: Optional[Any] = None,
        timeout: Optional[float] = None,
    ) -> LanguageResolutionResult:
        """Alias for resolve_to_english adhering to prompt naming conventions."""
        return self.resolve_to_english(
            url=url,
            initial_content=initial_content,
            http_client=http_client,
            preferred_language=preferred_language,
            language_handling=language_handling,
            source=source,
            table=table,
            timeout=timeout,
        )


_default_resolver = LanguageResolver()


def get_language_resolver() -> LanguageResolver:
    """Return the shared default LanguageResolver instance."""
    return _default_resolver


def resolve_to_english(
    url: str,
    initial_content: Optional[bytes] = None,
    http_client: Optional[ProductionHTTPClient] = None,
    preferred_language: str = "English",
    language_handling: str = "AUTO",
    source: Optional[Any] = None,
    table: Optional[Any] = None,
    timeout: Optional[float] = None,
) -> LanguageResolutionResult:
    """Convenience functional interface to resolve a target URL to English."""
    return _default_resolver.resolve_to_english(
        url=url,
        initial_content=initial_content,
        http_client=http_client,
        preferred_language=preferred_language,
        language_handling=language_handling,
        source=source,
        table=table,
        timeout=timeout,
    )


def ensure_english_language(
    url: str,
    initial_content: Optional[bytes] = None,
    http_client: Optional[ProductionHTTPClient] = None,
    preferred_language: str = "English",
    language_handling: str = "AUTO",
    source: Optional[Any] = None,
    table: Optional[Any] = None,
    timeout: Optional[float] = None,
) -> LanguageResolutionResult:
    """Convenience functional interface to ensure a target URL is in English."""
    return _default_resolver.ensure_english_language(
        url=url,
        initial_content=initial_content,
        http_client=http_client,
        preferred_language=preferred_language,
        language_handling=language_handling,
        source=source,
        table=table,
        timeout=timeout,
    )


__all__ = [
    "CachedLanguagePreference",
    "EnglishSwitchAction",
    "LanguageDetectionResult",
    "LanguageResolutionResult",
    "LanguageResolver",
    "MULTILINGUAL_TERM_EQUIVALENTS",
    "ensure_english_language",
    "expand_multilingual_terms",
    "get_language_resolver",
    "normalize_devanagari",
    "normalize_origin_path_key",
    "preserve_url_query_params",
    "resolve_to_english",
    "score_multilingual_match",
]
