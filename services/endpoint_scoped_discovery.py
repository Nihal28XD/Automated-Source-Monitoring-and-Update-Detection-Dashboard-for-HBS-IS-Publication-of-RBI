"""Endpoint-First, Publication-Scoped Interactive Browser Discovery.

Treats the configured Website URL as the primary discovery boundary, locates the
authoritative Publication Title heading on the rendered page (never using the
custom Table Name), inspects only its nearest publication container and associated
controls, locks subsequent navigation/acquisition to that publication identity,
rejects unrelated documents even if easier to download, and records an explicit
audit trail for every navigation decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import html as html_lib
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import unicodedata
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from services.source_destination_service import (
    is_homepage_url,
    is_site_chrome_label,
)
from services.universal_discovery_engine import (
    DocumentExportHandler,
    PublicationTitleMatcher,
    normalize_url,
)
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)

# Canonical failure codes required for endpoint-first, publication-scoped discovery
TARGET_HEADING_NOT_FOUND = "TARGET_HEADING_NOT_FOUND"
TARGET_LINK_NOT_FOUND = "TARGET_LINK_NOT_FOUND"
TARGET_NAVIGATION_FAILED = "TARGET_NAVIGATION_FAILED"
TARGET_DOWNLOAD_FAILED = "TARGET_DOWNLOAD_FAILED"
INVALID_ARTIFACT = "INVALID_ARTIFACT"
DISCOVERY_INCOMPLETE = "DISCOVERY_INCOMPLETE"
SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"

# Relationships explicitly allowed once a target publication scope is active
ALLOWED_NAVIGATION_RELATIONSHIPS = frozenset({
    "CONFIGURED_ENDPOINT",
    "TARGET_CONTROL",
    "TARGET_REPORT_VIEWER",
    "TARGET_EXPORT",
    "TARGET_PAGINATION",
    "AUTHORIZED_REDIRECT",
})

# Generic portal telemetry/navigation network patterns excluded from publication correlation
_GENERIC_NETWORK_SKIP_PATTERNS = (
    "updatecount",
    "getcount",
    "centralaudit",
    "saveaudit",
    "getportalfooters",
    "mainmenulist",
    "menumappinglist",
    "generatesessiontoken",
    "rsa_fetchdetails",
    "rsa_aesencryption",
    "login_getsaptoken",
    "/navbar",
    "/menu",
    "/footer",
    "/header",
    "/translations",
    "/i18n",
    "/api/hits",
    "/nav.json",
    "google-analytics",
    "fonts.googleapis",
    "favicon.ico",
)

SUPPORTED_DOC_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip")


def normalize_heading_text(text: str) -> str:
    """Normalize text for target-heading matching (HTML entities, Unicode NFKC, case, punctuation, whitespace)."""
    if not text:
        return ""
    s = html_lib.unescape(str(text))
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\u00a0", " ")
    s = PublicationTitleMatcher.normalize_text(s)
    s = PublicationTitleMatcher.expand_abbreviations(s)
    return re.sub(r"\s+", " ", s).strip()


def build_scoped_cache_key(endpoint_url: str, publication_title: str) -> str:
    """Build cache key combining normalized endpoint URL and normalized publication identity.

    Never keys solely on domain or URL so multiple tables sharing one endpoint stay isolated.
    """
    norm_ep = normalize_url(endpoint_url or "")
    norm_pub = normalize_heading_text(publication_title or "")
    return f"{norm_ep}||{norm_pub}"


@dataclass
class NavigationDecision:
    """Audit record for a single navigation or scope-enforcement decision."""

    from_url: str
    to_url: str
    action: str
    relationship: str
    allowed: bool
    reason: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from_url": self.from_url,
            "to_url": self.to_url,
            "action": self.action,
            "relationship": self.relationship,
            "allowed": self.allowed,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }


@dataclass
class AssociatedControl:
    """A document, viewer, export, tab, or navigation control belonging to a target container."""

    control_type: str  # PDF_LINK | EXCEL_LINK | CSV_LINK | DOCUMENT_LINK | DOWNLOAD_BUTTON | EXPORT_BUTTON | VIEW_REPORT_BUTTON | CLICKABLE_HEADING | TAB | DETAIL_LINK
    label: str
    href: Optional[str] = None
    selector: Optional[str] = None
    frame_url: Optional[str] = None
    data_attributes: Dict[str, str] = field(default_factory=dict)
    priority: int = 0
    is_direct_document: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "control_type": self.control_type,
            "label": self.label,
            "href": self.href,
            "selector": self.selector,
            "frame_url": self.frame_url,
            "data_attributes": dict(self.data_attributes),
            "priority": self.priority,
            "is_direct_document": self.is_direct_document,
        }


@dataclass
class EndpointHeadingMatch:
    """A target publication heading located on the configured endpoint with its immediate container context."""

    heading_text: str
    tag: str
    scope_id: str
    match_score: float
    exact: bool
    match_reason: str
    container_tag: str = ""
    container_text: str = ""
    sibling_metadata: str = ""
    data_attributes: Dict[str, str] = field(default_factory=dict)
    associated_controls: List[AssociatedControl] = field(default_factory=list)
    frame_url: Optional[str] = None
    is_multilingual_match: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "heading_text": self.heading_text,
            "tag": self.tag,
            "scope_id": self.scope_id,
            "match_score": round(self.match_score, 4),
            "exact": self.exact,
            "match_reason": self.match_reason,
            "container_tag": self.container_tag,
            "container_text": self.container_text[:400],
            "sibling_metadata": self.sibling_metadata[:250],
            "data_attributes": dict(self.data_attributes),
            "associated_controls": [c.to_dict() for c in self.associated_controls],
            "frame_url": self.frame_url,
            "is_multilingual_match": self.is_multilingual_match,
        }


@dataclass
class TargetPublicationScope:
    """Immutable-identity lock scoping discovery and navigation to one configured publication on one endpoint."""

    configured_endpoint_url: str
    publication_title: str
    publication_keywords: Optional[str] = None
    table_id: Optional[int] = None
    table_number: Optional[str] = None
    execution_id: Optional[str] = None
    normalized_endpoint_url: str = ""
    normalized_title: str = ""
    cache_key: str = ""
    locked: bool = False
    locked_heading_text: Optional[str] = None
    locked_scope_id: Optional[str] = None
    allowed_urls: Set[str] = field(default_factory=set)
    navigation_log: List[NavigationDecision] = field(default_factory=list)
    _dom_cache: Dict[str, List[EndpointHeadingMatch]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.normalized_endpoint_url = normalize_url(self.configured_endpoint_url)
        self.normalized_title = normalize_heading_text(self.publication_title)
        self.cache_key = build_scoped_cache_key(self.configured_endpoint_url, self.publication_title)
        if self.normalized_endpoint_url:
            self.allowed_urls.add(self.normalized_endpoint_url)

    def lock_to_heading(self, match: EndpointHeadingMatch) -> None:
        """Lock all subsequent navigation and candidate selection to the matched target heading."""
        self.locked = True
        self.locked_heading_text = match.heading_text
        self.locked_scope_id = match.scope_id
        for ctrl in match.associated_controls:
            if ctrl.href:
                norm_h = normalize_url(ctrl.href)
                if norm_h:
                    self.allowed_urls.add(norm_h)

    def is_navigation_allowed(self, target_url: str, *, relationship: str) -> Tuple[bool, str]:
        """Enforce strict navigation scope rules."""
        rel = (relationship or "").strip().upper()
        if rel not in ALLOWED_NAVIGATION_RELATIONSHIPS:
            return False, f"Blocked disallowed navigation relationship '{rel}' outside target publication scope."
        norm_t = normalize_url(target_url)
        if not norm_t:
            return False, "Blocked empty target URL."
        if rel == "CONFIGURED_ENDPOINT":
            return norm_t == self.normalized_endpoint_url, (
                "Matches configured endpoint." if norm_t == self.normalized_endpoint_url else "Differs from configured endpoint."
            )
        if rel in ("TARGET_CONTROL", "TARGET_REPORT_VIEWER", "TARGET_EXPORT", "TARGET_PAGINATION", "AUTHORIZED_REDIRECT"):
            return True, f"Allowed under '{rel}' for target '{self.publication_title}'."
        return False, f"Navigation '{target_url}' is outside scope."

    def record_navigation(
        self,
        *,
        from_url: str,
        to_url: str,
        action: str,
        relationship: str,
        reason: str,
        allowed: Optional[bool] = None,
    ) -> NavigationDecision:
        """Record a navigation decision (allowed or blocked) with explicit reason."""
        if allowed is None:
            allowed, check_reason = self.is_navigation_allowed(to_url, relationship=relationship)
            if not reason:
                reason = check_reason
        dec = NavigationDecision(
            from_url=from_url,
            to_url=to_url,
            action=action,
            relationship=relationship,
            allowed=bool(allowed),
            reason=reason,
        )
        self.navigation_log.append(dec)
        if allowed and to_url:
            norm_t = normalize_url(to_url)
            if norm_t:
                self.allowed_urls.add(norm_t)
        return dec

    def allows_candidate_text(self, candidate_title: str, candidate_context: str = "", candidate_url: str = "") -> Tuple[bool, float, str]:
        """Reject unrelated documents even if they are valid PDF/Excel files."""
        m_res = PublicationTitleMatcher.match(
            self.publication_title,
            candidate_title or "",
            candidate_context or "",
        )
        if m_res.matched:
            return True, m_res.score, m_res.reason
        if self.locked_heading_text:
            lock_norm = normalize_heading_text(self.locked_heading_text)
            cand_norm = normalize_heading_text(f"{candidate_title} {candidate_context}")
            if lock_norm and (lock_norm in cand_norm or cand_norm in lock_norm) and len(cand_norm) >= 6:
                return True, 0.90, f"Matches locked target heading '{self.locked_heading_text}'."
        if candidate_url and normalize_url(candidate_url) in self.allowed_urls and normalize_url(candidate_url) != self.normalized_endpoint_url:
            return True, max(0.82, m_res.score), "Direct URL belonging to locked target publication container."
        return False, m_res.score, m_res.reason

    def to_diagnostics(self) -> Dict[str, Any]:
        return {
            "configured_endpoint_url": self.configured_endpoint_url,
            "publication_title": self.publication_title,
            "cache_key": self.cache_key,
            "locked": self.locked,
            "locked_heading_text": self.locked_heading_text,
            "locked_scope_id": self.locked_scope_id,
            "allowed_urls_count": len(self.allowed_urls),
            "navigation_decisions": [d.to_dict() for d in self.navigation_log],
        }


def correlate_target_network_requests(
    requests_log: List[Dict[str, Any]],
    *,
    pre_action_index: int = 0,
    publication_title: str = "",
    container_doc_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Filter network XHR/fetch activity to requests correlated with the target interaction or identity."""
    norm_pub = normalize_heading_text(publication_title)
    pub_tokens = {t for t in norm_pub.split() if len(t) >= 4}
    doc_ids = {str(d).lower().strip() for d in (container_doc_ids or set()) if d and len(str(d).strip()) >= 3}

    correlated: List[Dict[str, Any]] = []
    for idx, req in enumerate(requests_log or []):
        url = str(req.get("url") or "")
        u_low = url.lower()
        if any(skip in u_low for skip in _GENERIC_NETWORK_SKIP_PATTERNS):
            continue
        is_after_action = idx >= pre_action_index and pre_action_index > 0
        payload_str = ""
        if req.get("payload") is not None:
            try:
                payload_str = str(req.get("payload"))[:2000].lower()
            except Exception:
                payload_str = ""
        id_hit = any(did in u_low or did in payload_str for did in doc_ids) if doc_ids else False
        token_hits = sum(1 for tok in pub_tokens if tok in u_low or tok in payload_str) if pub_tokens else 0
        if is_after_action or id_hit or token_hits >= 2:
            entry = dict(req)
            entry["_correlation_reason"] = (
                "doc_id_match" if id_hit else ("target_token_match" if token_hits >= 2 else "triggered_by_target_action")
            )
            correlated.append(entry)
    return correlated


def _classify_control_type(tag: str, label: str, href: Optional[str], data_attrs: Dict[str, str], is_heading_el: bool) -> Tuple[str, int, bool]:
    """Classify a control inside a target publication container with acquisition priority."""
    low_lbl = (label or "").lower()
    low_href = (href or "").lower()
    path_low = urlparse(low_href).path.lower() if low_href else ""
    all_blob = f"{low_lbl} {low_href} {' '.join(data_attrs.values()).lower()}"

    if path_low.endswith((".xlsx", ".xls")) or ".xlsx" in low_href or ".xls" in low_href:
        return "EXCEL_LINK", 100, True
    if path_low.endswith(".csv") or ".csv" in low_href:
        return "CSV_LINK", 95, True
    if path_low.endswith(".pdf") or ".pdf" in low_href:
        return "PDF_LINK", 90, True
    if any(path_low.endswith(ext) for ext in (".docx", ".doc", ".zip")):
        return "DOCUMENT_LINK", 85, True
    if any(k in low_lbl for k in ("export", "export to excel", "download excel", "download xlsx")):
        return "EXPORT_BUTTON", 80, False
    if any(k in low_lbl for k in ("download", "get pdf", "get file")):
        return "DOWNLOAD_BUTTON", 78, False
    if any(k in low_lbl for k in ("view report", "open report", "view data", "view table", "open viewer", "interactive")):
        return "VIEW_REPORT_BUTTON", 70, False
    if tag.lower() == "a" and href and not href.startswith(("#", "javascript:")):
        if any(k in all_blob for k in ("viewer", "opendocument", "report")):
            return "VIEW_REPORT_BUTTON", 68, False
        return "DETAIL_LINK", 55, False
    if is_heading_el or tag.lower() in ("a", "button", "span"):
        return "CLICKABLE_HEADING" if is_heading_el else "VIEW_REPORT_BUTTON", 65 if is_heading_el else 60, False
    if "tab" in (data_attrs.get("role") or "").lower():
        return "TAB", 40, False
    return "DETAIL_LINK", 30, False


# JS snippet run on the live page (and accessible same-origin iframes) to locate heading candidates
# and inspect each candidate's nearest publication container and immediate associated controls.
_DOM_HEADING_EXTRACTION_JS = """
() => {
  const results = [];
  const docIds = [];
  const MAX_ITEMS = 600;
  let seq = 0;

  function clean(s) {
    return (s || '').replace(/\\s+/g, ' ').trim();
  }

  function getAttrs(el) {
    const out = {};
    if (!el || !el.attributes) return out;
    for (const a of el.attributes) {
      if (a.name.startsWith('data-') || a.name === 'aria-label' || a.name === 'title' || a.name === 'role' || a.name === 'id') {
        out[a.name] = String(a.value || '').slice(0, 160);
      }
    }
    return out;
  }

  function findContainer(el) {
    const row = el.closest('tr, [role="row"], article, li, .card, .publication-item, .document-item, .views-row, .report-card, .report-item, .announcementbox, section');
    if (row) return row;
    let cur = el.parentElement;
    for (let i = 0; i < 3 && cur && cur !== document.body; i++) {
      const linkCount = cur.querySelectorAll('a, button, [role="link"], [role="button"], span.repNameLink').length;
      if (linkCount >= 1 && linkCount <= 12) return cur;
      cur = cur.parentElement;
    }
    return el.parentElement || el;
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0 || (el.innerText || '').trim().length > 0;
  }

  const candidateSelectors = [
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'tr', '[role="row"]',
    'span.repNameLink',
    'a', 'button', '[role="link"]', '[role="button"]',
    '.card-title', '.report-title', '.report-p', '.publication-title',
    'li', 'article', '.views-row', '.card'
  ].join(',');

  function isInSiteChrome(el) {
    if (!el || !el.closest) return false;
    if (el.closest('header, nav, footer, [role="banner"], [role="navigation"], [role="contentinfo"], .navbar, .navbar-brand, .site-logo, .header-logo, .brand-logo, .breadcrumb, .breadcrumbs, .skip-link')) {
      return true;
    }
    return false;
  }

  function isHomepageHref(href) {
    if (!href) return false;
    const raw = String(href).trim();
    if (!raw || raw === '#' || raw === '/') return true;
    try {
      const u = new URL(raw, window.location.href);
      if (u.origin === window.location.origin) {
        const p = (u.pathname || '').replace(/\\/+$/, '');
        if (!u.search && (p === '' || /^\\/(?:en|hi|en-in|hi-in)$/i.test(p))) return true;
      }
    } catch (_) {}
    return false;
  }

  const nodes = Array.from(document.querySelectorAll(candidateSelectors));
  const seenKey = new Set();

  for (const el of nodes) {
    if (results.length >= MAX_ITEMS) break;
    if (!isVisible(el)) continue;
    // Never treat ministry logos, headers, navbars, footers, or breadcrumbs as publication headings
    if (isInSiteChrome(el)) continue;
    // Skip very large layout containers
    if (['DIV', 'SECTION', 'ARTICLE', 'LI'].includes(el.tagName) && el.children.length > 10) continue;

    let headingText = '';
    if (el.tagName === 'TR' || el.getAttribute('role') === 'row') {
      const innerHeading = el.querySelector('a, span.repNameLink, h1, h2, h3, h4, h5, h6, td, th');
      headingText = clean(innerHeading ? (innerHeading.innerText || innerHeading.textContent) : (el.innerText || el.textContent));
    } else {
      headingText = clean(el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title'));
    }
    if (!headingText || headingText.length < 4 || headingText.length > 260) continue;

    const dedup = el.tagName + '::' + headingText.toLowerCase();
    if (seenKey.has(dedup)) continue;
    seenKey.add(dedup);

    const container = findContainer(el);
    // Avoid grabbing <body> as a container
    const safeContainer = (container && container !== document.body && container !== document.documentElement) ? container : el;

    let scopeId = safeContainer.getAttribute('data-rbi-scope-id');
    if (!scopeId) {
      scopeId = 'rbi-scope-' + (++seq);
      safeContainer.setAttribute('data-rbi-scope-id', scopeId);
    }

    const containerText = clean(safeContainer.innerText || safeContainer.textContent).slice(0, 600);
    let siblingMeta = '';
    if (safeContainer.tagName === 'TR') {
      siblingMeta = clean(Array.from(safeContainer.querySelectorAll('td, th')).map(c => c.innerText).join(' | ')).slice(0, 250);
    } else {
      const sib = el.nextElementSibling;
      if (sib) siblingMeta = clean(sib.innerText || sib.textContent).slice(0, 250);
    }

    // Collect ONLY controls inside THIS publication container (never page-wide unrelated links)
    const controls = [];
    const ctrlNodes = Array.from(safeContainer.querySelectorAll('a, button, [role="link"], [role="button"], [role="tab"], span.repNameLink, [data-href], [data-url], [data-download], [data-file]'));
    // If heading element itself is interactive and wasn't returned by querySelectorAll, include it
    if (['A', 'BUTTON'].includes(el.tagName) || el.getAttribute('role') === 'link' || el.classList.contains('repNameLink')) {
      if (!ctrlNodes.includes(el)) ctrlNodes.unshift(el);
    }

    let cSeq = 0;
    for (const c of ctrlNodes.slice(0, 20)) {
      if (!isVisible(c)) continue;
      if (isInSiteChrome(c)) continue;
      let ctrlId = c.getAttribute('data-rbi-ctrl-id');
      if (!ctrlId) {
        ctrlId = scopeId + '-c' + (++cSeq);
        c.setAttribute('data-rbi-ctrl-id', ctrlId);
      }
      const rawHref = c.getAttribute('href') || c.getAttribute('data-href') || c.getAttribute('data-url') || c.getAttribute('data-download') || c.getAttribute('data-file') || '';
      if (rawHref && isHomepageHref(rawHref)) continue;
      const cText = clean(c.innerText || c.textContent || c.getAttribute('aria-label') || c.getAttribute('title'));
      const cAttrs = getAttrs(c);
      controls.push({
        tag: c.tagName,
        label: cText.slice(0, 180),
        href: rawHref ? rawHref.trim() : null,
        selector: '[data-rbi-ctrl-id="' + ctrlId + '"]',
        data_attributes: cAttrs,
        is_heading_el: (c === el || el.contains(c) || c.contains(el)),
      });
    }

    results.push({
      tag: el.tagName,
      heading_text: headingText,
      scope_id: scopeId,
      container_tag: safeContainer.tagName,
      container_text: containerText,
      sibling_metadata: siblingMeta,
      in_site_chrome: isInSiteChrome(el),
      data_attributes: getAttrs(safeContainer),
      controls: controls,
    });
  }

  return results;
}
"""


def match_endpoint_entries(
    raw_entries: List[Dict[str, Any]],
    publication_title: str,
    *,
    base_url: str = "",
    publication_keywords: Optional[str] = None,
    allow_multilingual: bool = False,
    frame_url: Optional[str] = None,
) -> List[EndpointHeadingMatch]:
    """Match extracted DOM heading/container entries against the authoritative Publication Title.

    Never uses custom table_name.
    """
    target_clean = (publication_title or "").strip()
    if not target_clean:
        return []

    norm_target = normalize_heading_text(target_clean)
    kw_list = [k.strip().lower() for k in re.split(r"[,;]+", publication_keywords or "") if len(k.strip()) >= 3]

    matches: List[EndpointHeadingMatch] = []
    seen_scopes: Set[Tuple[str, str]] = set()

    for entry in raw_entries:
        h_text = str(entry.get("heading_text") or "").strip()
        if not h_text:
            continue
        # Never treat ministry/department logo banners, headers, navbars, or footers as publication headings
        if entry.get("in_site_chrome"):
            continue
        if is_site_chrome_label(h_text):
            continue
        scope_id = str(entry.get("scope_id") or "")
        cont_text = str(entry.get("container_text") or "")
        sib_meta = str(entry.get("sibling_metadata") or "")

        norm_h = normalize_heading_text(h_text)
        m_res = PublicationTitleMatcher.match(target_clean, h_text, "")
        is_ml = False
        matched = bool(m_res.matched)
        score = float(m_res.score)
        exact = bool(m_res.exact)
        reason = m_res.reason

        # Also check exact normalized containment when target omits trailing qualifier like "(All India)"
        if not matched and norm_target and norm_target in norm_h and len(norm_target) >= 8:
            # Guard against conflicting qualifiers (e.g. Industrial Workers / Agricultural Labourer)
            conflict_terms = ("industrial worker", "agricultural labourer", "rural labourer")
            if not any(ct in norm_h and ct not in norm_target for ct in conflict_terms):
                matched = True
                score = 0.88 if "(all india)" in norm_h or "all india" in norm_h else 0.82
                reason = f"Target title '{target_clean}' contained in rendered heading '{h_text}'."
        if not matched and allow_multilingual:
            from scrapers.language_resolver import score_multilingual_match
            ml_ok, ml_score, ml_reason = score_multilingual_match(
                target_clean,
                h_text,
                "",
                publication_keywords=publication_keywords,
            )
            if ml_ok:
                matched = True
                is_ml = True
                score = ml_score
                reason = ml_reason

        if not matched:
            continue

        # Subtle keyword boost ONLY on already-matched heading (never lets unrelated row match)
        if kw_list:
            blob = f"{h_text} {cont_text}".lower()
            hits = sum(1 for kw in kw_list if kw in blob)
            if hits:
                score = min(1.0, score + 0.03 * min(hits, 2))

        # Prefer heading tags / clickable anchor titles over outer wrapper rows for same scope_id
        tag = str(entry.get("tag") or "").upper()
        if tag in ("H1", "H2", "H3", "H4", "H5", "H6"):
            score = min(1.0, score + 0.02)
        if "all india" in norm_h and "all india" not in norm_target and "state" not in norm_target:
            score = min(1.0, score + 0.02)

        dedup_k = (scope_id, norm_h)
        if dedup_k in seen_scopes:
            continue
        seen_scopes.add(dedup_k)

        controls: List[AssociatedControl] = []
        ref_base = frame_url or base_url
        for rc in entry.get("controls") or []:
            raw_href = rc.get("href")
            abs_href = urljoin(ref_base, raw_href) if (raw_href and not str(raw_href).startswith(("javascript:", "#"))) else None
            # Reject homepage root links inside controls — never navigate to the site homepage as a publication
            if abs_href and is_homepage_url(abs_href, ref_base) and not any(
                (urlparse(abs_href).path or "").lower().endswith(ext) for ext in SUPPORTED_DOC_EXTENSIONS
            ):
                continue
            if rc.get("in_site_chrome"):
                continue
            c_attrs = dict(rc.get("data_attributes") or {})
            c_type, prio, is_doc = _classify_control_type(
                str(rc.get("tag") or ""),
                str(rc.get("label") or ""),
                abs_href,
                c_attrs,
                bool(rc.get("is_heading_el")),
            )
            controls.append(
                AssociatedControl(
                    control_type=c_type,
                    label=str(rc.get("label") or ""),
                    href=abs_href,
                    selector=rc.get("selector"),
                    frame_url=frame_url,
                    data_attributes=c_attrs,
                    priority=prio,
                    is_direct_document=is_doc,
                )
            )
        # Skip entries whose only controls were homepage/logo links that got filtered out
        if entry.get("controls") and not controls:
            continue
        controls.sort(key=lambda c: c.priority, reverse=True)

        matches.append(
            EndpointHeadingMatch(
                heading_text=h_text,
                tag=tag,
                scope_id=scope_id,
                match_score=score,
                exact=exact,
                match_reason=reason,
                container_tag=str(entry.get("container_tag") or ""),
                container_text=cont_text,
                sibling_metadata=sib_meta,
                data_attributes=dict(entry.get("data_attributes") or {}),
                associated_controls=controls,
                frame_url=frame_url,
                is_multilingual_match=is_ml,
            )
        )

    matches.sort(key=lambda m: (m.exact, m.match_score, len(m.associated_controls) > 0), reverse=True)
    return matches


@dataclass
class EndpointDiscoveryOutcome:
    """Consolidated result of endpoint-first, publication-scoped discovery."""

    success: bool
    status: str  # SUCCESS | TARGET_HEADING_NOT_FOUND | TARGET_LINK_NOT_FOUND | TARGET_NAVIGATION_FAILED | TARGET_DOWNLOAD_FAILED | INVALID_ARTIFACT | DISCOVERY_INCOMPLETE | SOURCE_UNAVAILABLE
    scope: TargetPublicationScope
    matched_heading: Optional[EndpointHeadingMatch] = None
    selected_control: Optional[AssociatedControl] = None
    document_url: Optional[str] = None
    artifact_type: Optional[str] = None
    raw_content: Optional[bytes] = None
    sha256: Optional[str] = None
    file_size: Optional[int] = None
    error_message: Optional[str] = None
    correlated_requests: List[Dict[str, Any]] = field(default_factory=list)
    unrelated_headings_ignored: int = 0

    def to_diagnostics(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "success": self.success,
            "scope": self.scope.to_diagnostics(),
            "matched_heading": self.matched_heading.to_dict() if self.matched_heading else None,
            "selected_control": self.selected_control.to_dict() if self.selected_control else None,
            "document_url": self.document_url,
            "artifact_type": self.artifact_type,
            "file_size": self.file_size,
            "sha256": self.sha256,
            "error_message": self.error_message,
            "correlated_requests_count": len(self.correlated_requests),
            "unrelated_headings_ignored": self.unrelated_headings_ignored,
        }


class EndpointScopedDiscoveryRunner:
    """Executes strict endpoint-first, publication-scoped discovery on a live Playwright page."""

    def __init__(self, artifact_validator: Optional[Any] = None) -> None:
        self._validator = artifact_validator

    def _validate_bytes(self, raw_bytes: bytes, *, mime_type: str = "", filename: str = "") -> Tuple[bool, str, str, str]:
        """Validate acquired bytes and compute SHA-256 strictly from actual bytes.

        Returns (valid, artifact_type, sha256, error_message).
        """
        if not raw_bytes:
            return False, "UNKNOWN", "", "Acquired document is empty."
        if self._validator is not None:
            res = self._validator.validate_and_hash_bytes(raw_bytes, mime_type=mime_type, filename=filename)
            return bool(res.valid), str(res.artifact_type or "UNKNOWN"), str(res.sha256 or ""), str(res.error or "")

        from services.artifact_validation_service import ArtifactValidationService
        svc = ArtifactValidationService()
        res = svc.validate_and_hash_bytes(raw_bytes, mime_type=mime_type, filename=filename)
        return bool(res.valid), str(res.artifact_type or "UNKNOWN"), str(res.sha256 or ""), str(res.error or "")

    def locate_target_on_current_page(
        self,
        page: Any,
        scope: TargetPublicationScope,
        *,
        allow_multilingual: bool = False,
        use_cache: bool = True,
    ) -> Tuple[List[EndpointHeadingMatch], int]:
        """Inspect rendered endpoint DOM (and accessible same-origin iframes) for target heading.

        Returns (matched_headings, total_entries_scanned).
        """
        current_url = getattr(page, "url", "") or scope.configured_endpoint_url
        cache_k = build_scoped_cache_key(current_url, scope.publication_title)
        if use_cache and cache_k in scope._dom_cache:
            cached = scope._dom_cache[cache_k]
            return cached, len(cached)

        all_matches: List[EndpointHeadingMatch] = []
        total_scanned = 0

        try:
            main_entries = page.evaluate(_DOM_HEADING_EXTRACTION_JS) or []
            total_scanned += len(main_entries)
            all_matches.extend(
                match_endpoint_entries(
                    main_entries,
                    scope.publication_title,
                    base_url=current_url,
                    publication_keywords=scope.publication_keywords,
                    allow_multilingual=allow_multilingual,
                    frame_url=None,
                )
            )
        except Exception as exc:
            logger.debug("Endpoint heading DOM extraction notice on %s: %s", current_url, exc)

        # Inspect accessible same-origin iframes only
        try:
            main_host = urlparse(scope.configured_endpoint_url).netloc.lower()
            main_frame = getattr(page, "main_frame", None)
            for fr in list(getattr(page, "frames", []) or []):
                if fr == main_frame:
                    continue
                fr_url = getattr(fr, "url", "") or ""
                if not fr_url or fr_url.startswith(("about:", "javascript:", "data:")):
                    continue
                if urlparse(fr_url).netloc.lower() != main_host:
                    continue
                try:
                    fr_entries = fr.evaluate(_DOM_HEADING_EXTRACTION_JS) or []
                    total_scanned += len(fr_entries)
                    all_matches.extend(
                        match_endpoint_entries(
                            fr_entries,
                            scope.publication_title,
                            base_url=fr_url,
                            publication_keywords=scope.publication_keywords,
                            allow_multilingual=allow_multilingual,
                            frame_url=fr_url,
                        )
                    )
                except Exception:
                    continue
        except Exception:
            pass

        all_matches.sort(key=lambda m: (m.exact, m.match_score, len(m.associated_controls) > 0), reverse=True)
        if use_cache:
            scope._dom_cache[cache_k] = all_matches
        return all_matches, total_scanned

    def run_on_page(
        self,
        page: Any,
        context: Any,
        scope: TargetPublicationScope,
        *,
        allow_multilingual: bool = False,
        network_responses: Optional[List[Dict[str, Any]]] = None,
        progress_callback: Optional[Callable[[str], None]] = None,
    ) -> EndpointDiscoveryOutcome:
        """Execute strict endpoint-first, target-locked discovery on an already-opened Playwright page."""
        def _emit(st: str) -> None:
            if progress_callback:
                try:
                    progress_callback(st)
                except Exception:
                    pass

        cur_url = getattr(page, "url", "") or scope.configured_endpoint_url
        scope.record_navigation(
            from_url=cur_url,
            to_url=scope.configured_endpoint_url,
            action="INSPECT_CONFIGURED_ENDPOINT",
            relationship="CONFIGURED_ENDPOINT",
            reason="Configured Website URL is the primary discovery boundary.",
            allowed=True,
        )

        # Install Blob hook on context safely
        try:
            DocumentExportHandler.install_blob_hook(context)
        except Exception:
            pass

        # Step 1: Locate target heading on the CURRENTLY RENDERED endpoint before navigating anywhere
        _emit("LOCATING_TARGET_HEADING")
        matches, total_scanned = self.locate_target_on_current_page(
            page,
            scope,
            allow_multilingual=allow_multilingual,
            use_cache=False,
        )

        if not matches:
            return EndpointDiscoveryOutcome(
                success=False,
                status=TARGET_HEADING_NOT_FOUND,
                scope=scope,
                error_message=(
                    f"{TARGET_HEADING_NOT_FOUND}: Publication heading '{scope.publication_title}' "
                    f"was not found on configured endpoint '{scope.configured_endpoint_url}' "
                    f"({total_scanned} rendered element(s) inspected)."
                ),
                unrelated_headings_ignored=total_scanned,
            )

        best_match = matches[0]
        unrelated_count = max(0, total_scanned - len(matches))

        # Step 2: Lock discovery scope to the matched target publication heading
        scope.lock_to_heading(best_match)
        _emit("TARGET_HEADING_LOCKED")

        # Step 3: Verify associated controls exist inside the target container
        if not best_match.associated_controls:
            return EndpointDiscoveryOutcome(
                success=False,
                status=TARGET_LINK_NOT_FOUND,
                scope=scope,
                matched_heading=best_match,
                error_message=(
                    f"{TARGET_LINK_NOT_FOUND}: Heading '{best_match.heading_text}' was located "
                    f"on '{scope.configured_endpoint_url}', but no associated document, viewer, or export control was found in its container."
                ),
                unrelated_headings_ignored=unrelated_count,
            )

        # Step 4: Follow ONLY publication-associated controls (ordered by priority)
        pre_net_count = len(network_responses or [])
        container_doc_ids: Set[str] = {
            v for k, v in best_match.data_attributes.items()
            if any(h in k.lower() for h in ("doc", "file", "report", "item", "id")) and v
        }
        last_failure_status = TARGET_DOWNLOAD_FAILED
        last_failure_reason = ""
        selected_ctrl: Optional[AssociatedControl] = None

        for ctrl in best_match.associated_controls[:5]:
            selected_ctrl = ctrl
            # Direct document URL belonging to target container
            if ctrl.is_direct_document and ctrl.href:
                allowed, a_reason = scope.is_navigation_allowed(ctrl.href, relationship="TARGET_CONTROL")
                scope.record_navigation(
                    from_url=cur_url,
                    to_url=ctrl.href,
                    action=f"DOWNLOAD_{ctrl.control_type}",
                    relationship="TARGET_CONTROL",
                    reason=f"Direct document control inside locked container '{best_match.heading_text}'. {a_reason}",
                    allowed=allowed,
                )
                if not allowed:
                    continue
                _emit("DOWNLOADING_TARGET_DOCUMENT")
                cap_bytes: Optional[bytes] = None
                cap_ct = ""
                cap_name = ctrl.href
                cap_err = ""
                try:
                    req_ctx = getattr(context, "request", None)
                    if req_ctx is not None:
                        api_resp = req_ctx.get(ctrl.href, timeout=25000)
                        if getattr(api_resp, "ok", False) or getattr(api_resp, "status", 0) == 200:
                            cap_bytes = api_resp.body()
                            headers = getattr(api_resp, "headers", None) or {}
                            cap_ct = str(headers.get("content-type") or headers.get("Content-Type") or "")
                        else:
                            cap_err = f"HTTP {getattr(api_resp, 'status', 'error')}"
                except Exception as req_exc:
                    cap_err = str(req_exc)
                if not cap_bytes:
                    try:
                        dl_cap = DocumentExportHandler.trigger_and_capture(
                            page,
                            lambda _u=ctrl.href: page.goto(_u, timeout=25000, wait_until="domcontentloaded"),
                            timeout_ms=15000,
                        )
                        if dl_cap and dl_cap.success and dl_cap.raw_bytes:
                            cap_bytes = dl_cap.raw_bytes
                            cap_ct = dl_cap.content_type or cap_ct
                            cap_name = dl_cap.file_name or cap_name
                        elif dl_cap and dl_cap.failure_reason:
                            cap_err = dl_cap.failure_reason
                    except Exception as nav_dl_exc:
                        if not cap_err:
                            cap_err = str(nav_dl_exc)
                if cap_bytes:
                    valid, art_type, sha, val_err = self._validate_bytes(
                        cap_bytes,
                        mime_type=cap_ct,
                        filename=cap_name,
                    )
                    if valid:
                        return EndpointDiscoveryOutcome(
                            success=True,
                            status="SUCCESS",
                            scope=scope,
                            matched_heading=best_match,
                            selected_control=ctrl,
                            document_url=ctrl.href,
                            artifact_type=art_type,
                            raw_content=cap_bytes,
                            sha256=sha,
                            file_size=len(cap_bytes),
                            correlated_requests=correlate_target_network_requests(
                                network_responses or [],
                                pre_action_index=pre_net_count,
                                publication_title=scope.publication_title,
                                container_doc_ids=container_doc_ids,
                            ),
                            unrelated_headings_ignored=unrelated_count,
                        )
                    last_failure_status = INVALID_ARTIFACT
                    last_failure_reason = f"{INVALID_ARTIFACT}: {val_err or 'Downloaded target document failed validation.'}"
                    continue
                last_failure_status = TARGET_DOWNLOAD_FAILED
                last_failure_reason = (
                    f"{TARGET_DOWNLOAD_FAILED}: Failed to download '{ctrl.href}' "
                    f"for '{best_match.heading_text}': {cap_err or 'empty response'}."
                )
                continue

            # Interactive control inside target container (clickable heading, view-report, export, download button, detail link)
            if not ctrl.selector:
                continue
            target_url_for_log = ctrl.href or cur_url
            rel = "TARGET_EXPORT" if ctrl.control_type in ("EXPORT_BUTTON", "DOWNLOAD_BUTTON") else (
                "TARGET_REPORT_VIEWER" if ctrl.control_type in ("VIEW_REPORT_BUTTON", "CLICKABLE_HEADING") else "TARGET_CONTROL"
            )
            scope.record_navigation(
                from_url=cur_url,
                to_url=target_url_for_log,
                action=f"CLICK_{ctrl.control_type}",
                relationship=rel,
                reason=f"Associated control '{ctrl.label[:80]}' inside locked container '{best_match.heading_text}'.",
                allowed=True,
            )
            _emit("FOLLOWING_TARGET_CONTROL")

            try:
                target_frame = page
                if ctrl.frame_url:
                    for fr in getattr(page, "frames", []) or []:
                        if getattr(fr, "url", "") == ctrl.frame_url:
                            target_frame = fr
                            break
                loc = target_frame.locator(ctrl.selector).first
                pre_pages = list(getattr(context, "pages", []) or [page])

                dl_timeout_ms = 15000 if ctrl.control_type in ("EXPORT_BUTTON", "DOWNLOAD_BUTTON") else (2500 if (ctrl.control_type == "CLICKABLE_HEADING" and not ctrl.href) else 6000)
                cap_res = DocumentExportHandler.trigger_and_capture(
                    page,
                    lambda _l=loc: _l.click(timeout=15000),
                    timeout_ms=dl_timeout_ms,
                )
                if cap_res and cap_res.success and cap_res.raw_bytes:
                    valid, art_type, sha, val_err = self._validate_bytes(
                        cap_res.raw_bytes,
                        mime_type=cap_res.content_type or "",
                        filename=cap_res.file_name or "",
                    )
                    if valid:
                        return EndpointDiscoveryOutcome(
                            success=True,
                            status="SUCCESS",
                            scope=scope,
                            matched_heading=best_match,
                            selected_control=ctrl,
                            document_url=cap_res.viewer_url or target_url_for_log,
                            artifact_type=art_type,
                            raw_content=cap_res.raw_bytes,
                            sha256=sha,
                            file_size=len(cap_res.raw_bytes),
                            correlated_requests=correlate_target_network_requests(
                                network_responses or [],
                                pre_action_index=pre_net_count,
                                publication_title=scope.publication_title,
                                container_doc_ids=container_doc_ids,
                            ),
                            unrelated_headings_ignored=unrelated_count,
                        )
                    last_failure_status = INVALID_ARTIFACT
                    last_failure_reason = f"{INVALID_ARTIFACT}: {val_err or 'Exported artifact failed validation.'}"
                    continue

                # Check if clicking opened a report viewer (in current page or delayed new tab/popup)
                post_pages = [p for p in (getattr(context, "pages", []) or [page]) if not (callable(getattr(p, "is_closed", None)) and p.is_closed())]
                if len(post_pages) <= len(pre_pages) and ctrl.control_type in ("CLICKABLE_HEADING", "VIEW_REPORT_BUTTON"):
                    wait_fn = getattr(page, "wait_for_timeout", None)
                    for _ in range(20):
                        if callable(wait_fn):
                            try:
                                wait_fn(500)
                            except Exception:
                                break
                        else:
                            time.sleep(0.05)
                            break
                        post_pages = [p for p in (getattr(context, "pages", []) or [page]) if not (callable(getattr(p, "is_closed", None)) and p.is_closed())]
                        if len(post_pages) > len(pre_pages):
                            break
                active_pg = post_pages[-1] if len(post_pages) > len(pre_pages) else page
                if active_pg is not page:
                    scope.record_navigation(
                        from_url=cur_url,
                        to_url=getattr(active_pg, "url", "") or target_url_for_log,
                        action="ENTER_TARGET_POPUP",
                        relationship="TARGET_REPORT_VIEWER",
                        reason=f"Popup/new tab opened directly by target control '{ctrl.label[:80]}'.",
                        allowed=True,
                    )

                # Fast-fail if popup immediately landed on an upstream report-viewer error page (e.g. BOE error.do)
                try:
                    pop_u = (getattr(active_pg, "url", "") or "").lower()
                    if active_pg is not page and ("/error.do" in pop_u or "/error.jsp" in pop_u):
                        err_txt = ""
                        try:
                            err_txt = (active_pg.inner_text("body") or "").replace("\n", " ").strip()[:200]
                        except Exception:
                            pass
                        try:
                            active_pg.close()
                        except Exception:
                            pass
                        last_failure_status = TARGET_NAVIGATION_FAILED
                        last_failure_reason = (
                            f"{TARGET_NAVIGATION_FAILED}: Upstream report viewer returned an error page "
                            f"({active_pg.url if hasattr(active_pg, 'url') else pop_u})"
                            + (f": {err_txt}" if err_txt else ".")
                        )
                        continue
                except Exception:
                    pass

                try:
                    from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
                    v_fr = ReportViewerExportHelper.wait_for_viewer_ready(active_pg, timeout_seconds=45.0)
                    if v_fr is not None:
                        _emit("EXPORTING_TARGET_REPORT")
                        ReportViewerExportHelper.inspect_and_select_latest_period_filter(v_fr, active_pg)
                        exp_out = ReportViewerExportHelper.execute_export_and_capture(
                            page=active_pg,
                            viewer_frame=v_fr,
                            preferred_format="XLSX",
                            timeout_ms=30000,
                        )
                        if exp_out.get("success") and exp_out.get("raw_bytes"):
                            raw_b = exp_out["raw_bytes"]
                            valid, art_type, sha, val_err = self._validate_bytes(
                                raw_b,
                                mime_type=str(exp_out.get("content_type") or ""),
                                filename=str(exp_out.get("filename") or ""),
                            )
                            if valid:
                                return EndpointDiscoveryOutcome(
                                    success=True,
                                    status="SUCCESS",
                                    scope=scope,
                                    matched_heading=best_match,
                                    selected_control=ctrl,
                                    document_url=getattr(active_pg, "url", "") or target_url_for_log,
                                    artifact_type=art_type,
                                    raw_content=raw_b,
                                    sha256=sha,
                                    file_size=len(raw_b),
                                    correlated_requests=correlate_target_network_requests(
                                        network_responses or [],
                                        pre_action_index=pre_net_count,
                                        publication_title=scope.publication_title,
                                        container_doc_ids=container_doc_ids,
                                    ),
                                    unrelated_headings_ignored=unrelated_count,
                                )
                            last_failure_status = INVALID_ARTIFACT
                            last_failure_reason = f"{INVALID_ARTIFACT}: {val_err or 'Viewer export failed validation.'}"
                            continue
                        last_failure_status = TARGET_DOWNLOAD_FAILED
                        last_failure_reason = (
                            f"{TARGET_DOWNLOAD_FAILED}: Report viewer loaded for '{best_match.heading_text}', "
                            f"but export failed: {exp_out.get('error') or 'no file captured'}."
                        )
                        continue
                except Exception as rv_exc:
                    logger.debug("Target report viewer export notice: %s", rv_exc)

                # Close target popup safely if it didn't produce a file and isn't the primary page
                if active_pg is not page:
                    try:
                        active_pg.close()
                    except Exception:
                        pass

                # Check if clicking navigated to a detail page with a document link belonging to this publication
                new_url = getattr(page, "url", "") or ""
                if new_url and is_homepage_url(new_url, scope.configured_endpoint_url) and not is_homepage_url(scope.configured_endpoint_url, scope.configured_endpoint_url):
                    scope.record_navigation(
                        from_url=cur_url,
                        to_url=new_url,
                        action="HOMEPAGE_NAVIGATION_REJECTED",
                        relationship="OUT_OF_SCOPE_HOMEPAGE",
                        reason=f"Control '{ctrl.label[:80]}' redirected to site homepage '{new_url}', which is never valid publication navigation.",
                        allowed=False,
                    )
                    last_failure_status = TARGET_NAVIGATION_FAILED
                    last_failure_reason = (
                        f"{TARGET_NAVIGATION_FAILED}: Control '{ctrl.label[:80]}' navigated to site homepage '{new_url}'. "
                        f"Homepage navigation is never a valid publication destination for '{best_match.heading_text}'."
                    )
                elif new_url and normalize_url(new_url) != normalize_url(cur_url):
                    last_failure_status = TARGET_NAVIGATION_FAILED
                    last_failure_reason = (
                        f"{TARGET_NAVIGATION_FAILED}: Control '{ctrl.label[:80]}' navigated to '{new_url}', "
                        f"but no valid report viewer or document artifact was produced for '{best_match.heading_text}'."
                    )
                else:
                    last_failure_status = TARGET_NAVIGATION_FAILED
                    last_failure_reason = (
                        f"{TARGET_NAVIGATION_FAILED}: Could not open viewer or download from control "
                        f"'{ctrl.label[:80]}' for '{best_match.heading_text}'."
                    )
            except Exception as ctrl_exc:
                last_failure_status = TARGET_NAVIGATION_FAILED
                last_failure_reason = (
                    f"{TARGET_NAVIGATION_FAILED}: Exception while activating target control "
                    f"'{ctrl.label[:80]}' for '{best_match.heading_text}': {ctrl_exc}"
                )

        # NEVER substitute an unrelated document if target control(s) failed!
        return EndpointDiscoveryOutcome(
            success=False,
            status=last_failure_status,
            scope=scope,
            matched_heading=best_match,
            selected_control=selected_ctrl,
            error_message=last_failure_reason or (
                f"{TARGET_DOWNLOAD_FAILED}: Target publication '{best_match.heading_text}' "
                "could not be acquired from its associated controls."
            ),
            correlated_requests=correlate_target_network_requests(
                network_responses or [],
                pre_action_index=pre_net_count,
                publication_title=scope.publication_title,
                container_doc_ids=container_doc_ids,
            ),
            unrelated_headings_ignored=unrelated_count,
        )


__all__ = [
    "ALLOWED_NAVIGATION_RELATIONSHIPS",
    "AssociatedControl",
    "DISCOVERY_INCOMPLETE",
    "EndpointDiscoveryOutcome",
    "EndpointHeadingMatch",
    "EndpointScopedDiscoveryRunner",
    "INVALID_ARTIFACT",
    "NavigationDecision",
    "SOURCE_UNAVAILABLE",
    "TARGET_DOWNLOAD_FAILED",
    "TARGET_HEADING_NOT_FOUND",
    "TARGET_LINK_NOT_FOUND",
    "TARGET_NAVIGATION_FAILED",
    "TargetPublicationScope",
    "build_scoped_cache_key",
    "correlate_target_network_requests",
    "match_endpoint_entries",
    "normalize_heading_text",
]
