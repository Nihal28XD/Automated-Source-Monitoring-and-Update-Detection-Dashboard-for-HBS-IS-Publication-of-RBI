"""Universal Publication Discovery and Acquisition Engine.

Provides reusable, website-agnostic discovery, matching, navigation, report-viewer,
and document-export components that work across arbitrary portals while preserving
existing source-specific adapters as Stage 1 optimizations.
"""

from __future__ import annotations

import base64
import hashlib
import heapq
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from services.artifact_validation_service import ArtifactValidationService, ValidatedArtifact
from services.automated_strategy_runner import AutomatedStrategyRunner as AutomatedAcquisitionOrchestrator
from services.comparison_service import ComparisonService as HashComparisonService
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)

# Format priority: XLSX > XLS > CSV > PDF > VIEWER/DETAIL_PAGE
FORMAT_PRIORITY: Dict[str, int] = {
    "XLSX": 100,
    "XLS": 90,
    "CSV": 80,
    "PDF": 70,
    "DOCX": 60,
    "DOC": 55,
    "ZIP": 50,
    "REPORT_VIEWER": 30,
    "DETAIL_PAGE": 20,
    "UNKNOWN": 0,
}

# Common abbreviations expanded symmetrically during publication title matching
_ABBREVIATION_MAP: Dict[str, str] = {
    "cpi": "consumer price index",
    "wpi": "wholesale price index",
    "iip": "index of industrial production",
    "gdp": "gross domestic product",
    "gva": "gross value added",
    "rbi": "reserve bank of india",
    "mospi": "ministry of statistics and programme implementation",
    "hbs": "handbook of statistics",
    "qtr": "quarterly",
    "ann": "annual",
    "yr": "year",
    "avg": "average",
    "incl": "including",
    "excl": "excluding",
    "mfg": "manufacturing",
    "agri": "agriculture",
    "stat": "statistics",
    "stats": "statistics",
}

# Generic terms that alone MUST NOT cause a false match between unrelated publications
_GENERIC_TERMS: Set[str] = {
    "cpi",
    "consumer",
    "price",
    "prices",
    "index",
    "rbi",
    "reserve",
    "bank",
    "india",
    "wages",
    "and",
    "of",
    "for",
    "the",
    "in",
    "on",
    "to",
    "by",
    "report",
    "reports",
    "table",
    "tables",
    "data",
    "statistics",
    "statistical",
    "publication",
    "publications",
    "bulletin",
    "series",
    "monthly",
    "annual",
    "quarterly",
    "weekly",
    "daily",
    "download",
    "export",
    "view",
    "pdf",
    "xlsx",
    "xls",
    "csv",
}

# Mutually distinguishing qualifier groups (if target specifies one and candidate specifies another, penalize)
_GEOGRAPHY_CONFLICTS: List[Tuple[Set[str], Set[str]]] = [
    ({"all india", "all-india", "national"}, {"state-wise", "statewise", "state wise", "states"}),
    ({"rural labourer", "rural labourers", "agricultural labourer", "industrial worker", "industrial workers"}, {"rural, urban, combined", "rural urban combined"}),
]

# Init script injected into Playwright contexts to capture Blobs even if URL.revokeObjectURL runs immediately
_BLOB_CAPTURE_INIT_SCRIPT = """
(() => {
  if (window.__rbiBlobHookInstalled) return;
  window.__rbiBlobHookInstalled = true;
  window.__capturedBlobs = window.__capturedBlobs || [];
  const origCreate = URL.createObjectURL;
  URL.createObjectURL = function(obj) {
    const url = origCreate.apply(this, arguments);
    try {
      if (obj instanceof Blob && obj.size > 0 && obj.size <= 50 * 1024 * 1024) {
        const reader = new FileReader();
        reader.onloadend = function() {
          try {
            const res = reader.result || '';
            const idx = typeof res === 'string' ? res.indexOf(',') : -1;
            const b64 = idx >= 0 ? res.slice(idx + 1) : '';
            if (b64) {
              window.__capturedBlobs.push({
                url: url,
                type: obj.type || '',
                size: obj.size,
                b64: b64,
                ts: Date.now()
              });
              if (window.__capturedBlobs.length > 10) window.__capturedBlobs.shift();
            }
          } catch (e) {}
        };
        reader.readAsDataURL(obj);
      }
    } catch (e) {}
    return url;
  };
  if (window.navigator && typeof window.navigator.msSaveOrOpenBlob === 'function') {
    const origMs = window.navigator.msSaveOrOpenBlob.bind(window.navigator);
    window.navigator.msSaveOrOpenBlob = function(blob, name) {
      try {
        if (blob instanceof Blob && blob.size > 0) {
          const reader = new FileReader();
          reader.onloadend = function() {
            const res = reader.result || '';
            const idx = typeof res === 'string' ? res.indexOf(',') : -1;
            if (idx >= 0) {
              window.__capturedBlobs.push({ url: 'msSaveBlob:' + (name || 'export'), type: blob.type || '', size: blob.size, b64: res.slice(idx + 1), ts: Date.now() });
            }
          };
          reader.readAsDataURL(blob);
        }
      } catch (e) {}
      return origMs(blob, name);
    };
  }
})();
"""


def normalize_url(url: str) -> str:
    """Normalize a URL for loop-free registry comparison (preserve SPA hash routes)."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = re.sub(r"/+", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    query_pairs = sorted(parse_qsl(parsed.query, keep_blank_values=True))
    query = urlencode(query_pairs)
    # Preserve SPA hash route if it looks like a route (starts with / or !/)
    frag = parsed.fragment.strip()
    if frag and not (frag.startswith("/") or frag.startswith("!/")):
        frag = ""
    return urlunparse((scheme, netloc, path, "", query, frag))


class VisitedPageRegistry:
    """Tracks visited URLs, DOM content hashes, and page titles to prevent loops and redundant loads."""

    def __init__(self) -> None:
        self.visited_urls: Set[str] = set()
        self.dom_hashes: Set[str] = set()
        self.url_to_title: Dict[str, str] = {}

    def is_visited(self, url: str) -> bool:
        """Return True if the normalized URL has already been visited."""
        norm = normalize_url(url)
        return bool(norm and norm in self.visited_urls)

    def mark_visited(self, url: str, dom_text: str = "", title: str = "") -> bool:
        """Record URL (and optional DOM fingerprint). Returns False if already visited."""
        norm = normalize_url(url)
        already = bool(norm and norm in self.visited_urls)
        if norm:
            self.visited_urls.add(norm)
            if title:
                self.url_to_title[norm] = title
        if dom_text:
            h = hashlib.sha256(dom_text.encode("utf-8", errors="ignore")).hexdigest()[:16]
            self.dom_hashes.add(h)
        return not already

    def is_dom_seen(self, dom_text: str) -> bool:
        """Return True if an identical DOM fingerprint was already inspected."""
        if not dom_text:
            return False
        h = hashlib.sha256(dom_text.encode("utf-8", errors="ignore")).hexdigest()[:16]
        return h in self.dom_hashes


@dataclass
class NavigationNode:
    """Node in the interactive discovery navigation graph."""

    url: str
    title: str
    depth: int
    parent_url: Optional[str] = None
    via_action: str = "initial"
    score: float = 0.0


class NavigationGraph:
    """Priority-ordered traversal graph with parent tracking and loop prevention."""

    def __init__(self, registry: Optional[VisitedPageRegistry] = None) -> None:
        self.registry = registry or VisitedPageRegistry()
        self.nodes: Dict[str, NavigationNode] = {}
        self._heap: List[Tuple[float, int, str]] = []
        self._counter: int = 0

    def add_destination(
        self,
        url: str,
        title: str,
        depth: int,
        parent_url: Optional[str] = None,
        via_action: str = "link",
        score: float = 0.0,
    ) -> bool:
        """Enqueue an unvisited destination ordered by descending relevance score."""
        norm = normalize_url(url)
        if not norm or self.registry.is_visited(norm) or norm in self.nodes:
            return False
        node = NavigationNode(
            url=url,
            title=title,
            depth=depth,
            parent_url=parent_url,
            via_action=via_action,
            score=score,
        )
        self.nodes[norm] = node
        self._counter += 1
        heapq.heappush(self._heap, (-score, self._counter, norm))
        return True

    def pop_next(self) -> Optional[NavigationNode]:
        """Pop the highest-scoring unvisited destination."""
        while self._heap:
            _, _, norm = heapq.heappop(self._heap)
            if not self.registry.is_visited(norm):
                return self.nodes.get(norm)
        return None

    def get_path(self, url: str) -> List[str]:
        """Reconstruct breadcrumb navigation path from starting URL to the given URL."""
        path: List[str] = []
        cur_norm = normalize_url(url)
        seen: Set[str] = set()
        while cur_norm and cur_norm not in seen:
            seen.add(cur_norm)
            node = self.nodes.get(cur_norm)
            if not node:
                break
            label = f"{node.title or node.url} [{node.via_action}]"
            path.append(label)
            cur_norm = normalize_url(node.parent_url) if node.parent_url else ""
        path.reverse()
        return path


@dataclass
class TitleMatchResult:
    """Structured result of matching a candidate against the configured Publication Title."""

    score: float
    matched: bool
    exact: bool
    needs_review: bool
    reason: str
    specific_overlap: int = 0


class PublicationTitleMatcher:
    """Matches candidate titles and contexts against the authoritative Publication Title."""

    @staticmethod
    def normalize_text(text: str) -> str:
        """Normalize case, whitespace, hyphens/dashes, slashes, and punctuation."""
        if not text:
            return ""
        s = text.lower().strip()
        s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
        s = re.sub(r"[/_|]+", " ", s)
        s = re.sub(r"\s*-\s*", " ", s)
        s = re.sub(r"[^\w\s]", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    @classmethod
    def expand_abbreviations(cls, normalized_text: str) -> str:
        """Expand known domain abbreviations in normalized text."""
        tokens = normalized_text.split()
        expanded: List[str] = []
        for tok in tokens:
            if tok in _ABBREVIATION_MAP:
                expanded.extend(_ABBREVIATION_MAP[tok].split())
            else:
                expanded.append(tok)
        return " ".join(expanded)

    @classmethod
    def _specific_tokens(cls, expanded_text: str) -> Set[str]:
        return {t for t in expanded_text.split() if len(t) >= 2 and t not in _GENERIC_TERMS}

    @staticmethod
    def _extract_table_number(text: str) -> Optional[str]:
        """Extract explicit dotted table number like '2.10' or '3.6' without truncating trailing zeros."""
        m = re.search(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b", text or "", re.IGNORECASE)
        return m.group(1) if m else None

    @classmethod
    def match(
        cls,
        publication_title: str,
        candidate_title: str,
        parent_context: str = "",
    ) -> TitleMatchResult:
        """Score how well candidate_title (+ optional parent_context) matches publication_title."""
        if not publication_title or not candidate_title:
            return TitleMatchResult(0.0, False, False, False, "Empty title")

        req_tbl = cls._extract_table_number(publication_title)
        cand_tbl = cls._extract_table_number(candidate_title)
        if req_tbl and cand_tbl != req_tbl:
            return TitleMatchResult(
                0.05 if cand_tbl else 0.15,
                False,
                False,
                False,
                f"Table number mismatch: candidate '{cand_tbl}' != target '{req_tbl}'",
            )

        norm_target = cls.normalize_text(publication_title)
        norm_cand = cls.normalize_text(candidate_title)
        if not norm_target or not norm_cand:
            return TitleMatchResult(0.0, False, False, False, "Empty normalized title")

        if norm_target == norm_cand:
            return TitleMatchResult(1.0, True, True, False, "Exact normalized title match", len(norm_target.split()))

        exp_target = cls.expand_abbreviations(norm_target)
        exp_cand = cls.expand_abbreviations(norm_cand)
        if exp_target == exp_cand:
            return TitleMatchResult(0.98, True, True, False, "Exact title match after abbreviation expansion", len(exp_target.split()))

        # Check explicit geography/series conflicts before substring/token scoring
        cand_blob = f"{norm_cand} {cls.normalize_text(parent_context)}"
        for g_a, g_b in _GEOGRAPHY_CONFLICTS:
            target_in_a = any(p in norm_target for p in g_a)
            target_in_b = any(p in norm_target for p in g_b)
            cand_in_a = any(p in cand_blob for p in g_a)
            cand_in_b = any(p in cand_blob for p in g_b)
            if (target_in_a and cand_in_b and not cand_in_a) or (target_in_b and cand_in_a and not cand_in_b):
                return TitleMatchResult(0.15, False, False, False, "Conflicting geography/series qualifier")

        target_spec = cls._specific_tokens(exp_target)
        cand_spec = cls._specific_tokens(exp_cand)
        ctx_spec = cls._specific_tokens(cls.expand_abbreviations(cls.normalize_text(parent_context)))
        combined_cand_spec = cand_spec | ctx_spec

        # Guard against generic-only overlap (e.g. only "consumer", "price", "index", "rbi")
        spec_overlap = target_spec & combined_cand_spec
        if target_spec and not spec_overlap:
            return TitleMatchResult(0.1, False, False, False, "Only generic terms overlap; specific tokens missing", 0)

        # Substring match when all specific tokens align
        if exp_target in exp_cand or (len(exp_cand) >= 8 and exp_cand in exp_target):
            coverage = len(spec_overlap) / max(1, len(target_spec))
            if coverage >= 0.75:
                return TitleMatchResult(0.90, True, False, False, "Substring match with specific token alignment", len(spec_overlap))

        # Token Jaccard + specific token recall
        t_all = set(exp_target.split())
        c_all = set(exp_cand.split())
        recall_spec = len(spec_overlap) / max(1, len(target_spec)) if target_spec else len(t_all & c_all) / max(1, len(t_all))
        jaccard = len(t_all & c_all) / max(1, len(t_all | c_all))
        score = round(0.65 * recall_spec + 0.35 * jaccard, 4)

        # Extra check: if target has specific tokens not present in candidate, penalize
        missing_spec = target_spec - combined_cand_spec
        if missing_spec and recall_spec < 0.6:
            return TitleMatchResult(score * 0.5, False, False, False, f"Missing specific target tokens: {sorted(missing_spec)}", len(spec_overlap))

        if score >= 0.65 and recall_spec >= 0.7:
            return TitleMatchResult(score, True, False, False, f"Strong token match (recall={recall_spec:.2f})", len(spec_overlap))
        if score >= 0.45 and recall_spec >= 0.5:
            return TitleMatchResult(score, True, False, True, f"Partial match requiring review (score={score:.2f})", len(spec_overlap))

        return TitleMatchResult(score, False, False, False, f"Insufficient title similarity (score={score:.2f})", len(spec_overlap))


@dataclass
class RankedCandidate:
    """Candidate ranked by publication match quality and document format priority."""

    title: str
    url: str
    format: str = "UNKNOWN"
    parent_context: str = ""
    match_result: TitleMatchResult = field(default_factory=lambda: TitleMatchResult(0.0, False, False, False, ""))
    composite_score: float = 0.0
    action_type: str = "link"  # link | export_button | viewer | detail_page | search_result
    selector_hint: Optional[str] = None


class CandidateRankingService:
    """Ranks candidate documents and navigation links using PublicationTitleMatcher."""

    @staticmethod
    def rank(
        publication_title: str,
        candidates: List[Dict[str, Any]],
    ) -> Tuple[List[RankedCandidate], bool]:
        """Rank candidates and return (sorted_candidates, ambiguous_tie)."""
        ranked: List[RankedCandidate] = []
        for c in candidates:
            title = (c.get("title") or c.get("text") or "").strip()
            url = (c.get("url") or c.get("document_url") or "").strip()
            fmt = (c.get("format") or "UNKNOWN").upper()
            ctx = (c.get("parent_context") or c.get("section") or "").strip()
            mr = PublicationTitleMatcher.match(publication_title, title, parent_context=ctx)
            fmt_bonus = FORMAT_PRIORITY.get(fmt, 0) / 1000.0
            comp = round(mr.score + fmt_bonus, 4)
            ranked.append(
                RankedCandidate(
                    title=title,
                    url=url,
                    format=fmt,
                    parent_context=ctx,
                    match_result=mr,
                    composite_score=comp,
                    action_type=c.get("action_type", "link"),
                    selector_hint=c.get("selector_hint"),
                )
            )
        ranked.sort(key=lambda r: r.composite_score, reverse=True)
        ambiguous = False
        matched_list = [r for r in ranked if r.match_result.matched]
        if len(matched_list) >= 2:
            top, second = matched_list[0], matched_list[1]
            if (
                abs(top.match_result.score - second.match_result.score) <= 0.03
                and PublicationTitleMatcher.normalize_text(top.title) != PublicationTitleMatcher.normalize_text(second.title)
                and not top.match_result.exact
            ):
                ambiguous = True
        return ranked, ambiguous


@dataclass
class ExportCaptureResult:
    """Result of triggering an export or downloading a document in a browser."""

    success: bool
    raw_bytes: bytes = b""
    file_name: Optional[str] = None
    content_type: Optional[str] = None
    http_status: Optional[int] = None
    mechanism: str = "NONE"
    failure_reason: Optional[str] = None
    viewer_url: Optional[str] = None


class DocumentExportHandler:
    """Captures genuine XLSX/XLS/CSV/PDF bytes from downloads, XHR responses, or Blob URLs."""

    @staticmethod
    def install_blob_hook(context: Any) -> None:
        """Install init script on a Playwright BrowserContext to capture ephemeral Blobs."""
        try:
            context.add_init_script(_BLOB_CAPTURE_INIT_SCRIPT)
        except Exception as exc:
            logger.debug("Could not install Blob capture init script: %s", exc)

    @staticmethod
    def _is_doc_content_type(ct: str) -> bool:
        ct_l = (ct or "").lower()
        return any(
            sig in ct_l
            for sig in (
                "application/pdf",
                "spreadsheetml",
                "ms-excel",
                "text/csv",
                "application/csv",
                "application/octet-stream",
                "application/zip",
            )
        )

    @classmethod
    def trigger_and_capture(
        cls,
        page: Any,
        click_fn: Callable[[], None],
        timeout_ms: int = 15000,
    ) -> ExportCaptureResult:
        """Register download/popup/response listeners BEFORE clicking, then capture real bytes."""
        captured_responses: List[Tuple[bytes, str, str, int]] = []
        opened_popups: List[Any] = []
        page_closed = False

        def _on_resp(resp: Any) -> None:
            try:
                ct = (resp.headers or {}).get("content-type", "")
                cd = (resp.headers or {}).get("content-disposition", "")
                if cls._is_doc_content_type(ct) or "attachment" in cd.lower():
                    body = resp.body()
                    if body:
                        fname = None
                        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
                        if m:
                            fname = m.group(1).strip()
                        captured_responses.append((body, fname or "export.bin", ct, resp.status))
            except Exception:
                pass

        def _on_popup(pop: Any) -> None:
            opened_popups.append(pop)

        def _on_close(_pg: Any = None) -> None:
            nonlocal page_closed
            page_closed = True

        page.on("response", _on_resp)
        page.on("popup", _on_popup)
        page.on("close", _on_close)

        try:
            try:
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    click_fn()
                dl = dl_info.value
                path = dl.path()
                raw = b""
                if path:
                    with open(path, "rb") as fh:
                        raw = fh.read()
                if raw:
                    return ExportCaptureResult(
                        success=True,
                        raw_bytes=raw,
                        file_name=dl.suggested_filename,
                        mechanism="BROWSER_DOWNLOAD",
                        viewer_url=getattr(page, "url", None),
                    )
            except Exception as dl_exc:
                # Check if an XHR/fetch binary response arrived
                if captured_responses:
                    body, fname, ct, status = captured_responses[-1]
                    return ExportCaptureResult(
                        success=True,
                        raw_bytes=body,
                        file_name=fname,
                        content_type=ct,
                        http_status=status,
                        mechanism="XHR_RESPONSE",
                        viewer_url=getattr(page, "url", None),
                    )

                # Check if our Blob init-script hook captured a Blob (including immediately revoked Blobs)
                if not page_closed:
                    try:
                        blobs = page.evaluate("() => (window.__capturedBlobs || []).slice()")
                        if blobs:
                            latest = blobs[-1]
                            raw = base64.b64decode(latest["b64"])
                            if raw:
                                return ExportCaptureResult(
                                    success=True,
                                    raw_bytes=raw,
                                    file_name="blob_export",
                                    content_type=latest.get("type"),
                                    mechanism="BLOB_EXPORT",
                                    viewer_url=getattr(page, "url", None),
                                )
                    except Exception:
                        pass

                # Check if a popup opened with a direct downloadable/PDF response
                if opened_popups:
                    pop = opened_popups[-1]
                    try:
                        pop.wait_for_load_state("domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    if captured_responses:
                        body, fname, ct, status = captured_responses[-1]
                        return ExportCaptureResult(
                            success=True,
                            raw_bytes=body,
                            file_name=fname,
                            content_type=ct,
                            http_status=status,
                            mechanism="POPUP_EXPORT",
                            viewer_url=getattr(pop, "url", None),
                        )

                if page_closed:
                    return ExportCaptureResult(
                        success=False,
                        failure_reason="Report viewer closed before the document was acquired.",
                    )
                return ExportCaptureResult(
                    success=False,
                    failure_reason=f"Export download did not complete: {dl_exc}",
                )
        finally:
            try:
                page.remove_listener("response", _on_resp)
                page.remove_listener("popup", _on_popup)
                page.remove_listener("close", _on_close)
            except Exception:
                pass

        return ExportCaptureResult(success=False, failure_reason="No document bytes captured after export.")


class ReportViewerHandler:
    """Detects and triggers export controls on both RBI DBIE and generic interactive viewers."""

    EXPORT_SELECTORS: List[str] = [
        "button:has-text('Export')",
        "a:has-text('Export')",
        "button:has-text('Download Excel')",
        "a:has-text('Download Excel')",
        "button:has-text('Excel')",
        "a:has-text('Excel')",
        "button:has-text('XLSX')",
        "a:has-text('XLSX')",
        "button:has-text('CSV')",
        "a:has-text('CSV')",
        "button:has-text('Download PDF')",
        "a:has-text('Download PDF')",
        "button:has-text('Download')",
        "a[download]",
        "[title*='Export' i]",
        "[aria-label*='Export' i]",
    ]

    @classmethod
    def find_and_export(cls, page: Any, timeout_ms: int = 15000) -> ExportCaptureResult:
        """Locate an export control on the active viewer page (or iframes) and capture bytes."""
        for attempt in range(2):
            targets = [page] + list(getattr(page, "frames", []) or [])
            for target in targets:
                for sel in cls.EXPORT_SELECTORS:
                    try:
                        loc = target.locator(sel).first
                        if loc.count() > 0 and loc.is_visible():
                            def _do_click(el=loc) -> None:
                                el.click(timeout=5000)
                                # If clicking opens a format submenu/dialog, click Excel/XLSX/OK if visible
                                for sub_sel in (
                                    "[role='menuitem']:has-text('Excel')",
                                    "[role='menuitem']:has-text('XLSX')",
                                    "[role='menuitem']:has-text('CSV')",
                                    "[role='dialog'] button:has-text('Export')",
                                    "[role='dialog'] button:has-text('OK')",
                                    ".sapMDialog button:has-text('Export')",
                                    ".sapMDialog button:has-text('OK')",
                                ):
                                    try:
                                        sub = page.locator(sub_sel).first
                                        if sub.count() > 0 and sub.is_visible():
                                            sub.click(timeout=3000)
                                            break
                                    except Exception:
                                        pass

                            res = DocumentExportHandler.trigger_and_capture(page, _do_click, timeout_ms=timeout_ms)
                            if res.success:
                                return res
                    except Exception:
                        continue
            if attempt == 0:
                try:
                    page.wait_for_selector(", ".join(cls.EXPORT_SELECTORS[:8]), state="visible", timeout=2500)
                except Exception:
                    pass

        # Fallback to ReportViewerExportHelper only when a report viewer URL or embedded viewer frame is detected
        try:
            from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
            is_rv = ReportViewerExportHelper.is_report_viewer_url(getattr(page, "url", "") or "") or (
                ReportViewerExportHelper.detect_viewer_frame(page) is not None
            )
            if is_rv:
                vframe, _ready_err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(page, timeout_seconds=25.0)
                if vframe is not None:
                    rv_res = ReportViewerExportHelper.execute_export_and_capture(
                        page, vframe, preferred_format="XLSX", timeout_ms=max(timeout_ms, 25000)
                    )
                    if rv_res.get("success") and rv_res.get("raw_bytes"):
                        return ExportCaptureResult(
                            success=True,
                            raw_bytes=rv_res["raw_bytes"],
                            file_name=rv_res.get("filename") or rv_res.get("file_name") or "viewer_export.xlsx",
                            content_type=rv_res.get("content_type"),
                            http_status=rv_res.get("http_status") or 200,
                            mechanism=rv_res.get("download_mechanism") or "REPORT_VIEWER",
                            viewer_url=getattr(page, "url", None),
                        )
        except Exception:
            pass

        return ExportCaptureResult(
            success=False,
            failure_reason="Export/download option not found or did not produce a valid file.",
            viewer_url=getattr(page, "url", None),
        )


@dataclass
class DiscoveryTrace:
    """Complete diagnostic trace required for every discovery/acquisition attempt."""

    starting_url: str
    publication_title: str
    discovery_paths_inspected: List[str] = field(default_factory=list)
    candidate_titles_found: List[str] = field(default_factory=list)
    selected_candidate: Optional[str] = None
    selection_reason: Optional[str] = None
    acquisition_method: Optional[str] = None
    document_format: Optional[str] = None
    byte_size: int = 0
    validation_result: Optional[str] = None
    sha256: Optional[str] = None
    final_status: str = "DISCOVERY_FAILED"
    failure_reason: Optional[str] = None
    raw_bytes: bytes = b""


class InteractiveDiscoveryEngine:
    """Universal multi-level interactive discovery engine using Playwright."""

    def __init__(
        self,
        max_depth: int = 4,
        max_pages: int = 20,
        max_pagination_hops: int = 5,
        viewer_export_timeout_seconds: float = 30.0,
        validator: Optional[ArtifactValidationService] = None,
    ) -> None:
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.max_pagination_hops = max_pagination_hops
        self.viewer_export_timeout_seconds = viewer_export_timeout_seconds
        self.validator = validator or ArtifactValidationService()

    @staticmethod
    def _wait_for_spa_content_ready(page: Any, timeout_ms: int = 7500) -> None:
        """Wait for dynamic SPA/Angular/SAP content to finish rendering using observable DOM readiness."""
        try:
            page.wait_for_load_state("networkidle", timeout=min(1200, timeout_ms))
        except Exception:
            pass

        deadline = time.monotonic() + (timeout_ms / 1000.0)
        prev_sig: Optional[Tuple[int, int]] = None
        dbie_wait_iters = 0
        while time.monotonic() < deadline:
            try:
                state = page.evaluate(
                    """() => {
                      const busy = Array.from(document.querySelectorAll(
                        '.sapUiLocalBusyIndicator, [aria-busy="true"], .loading, .spinner'
                      )).some(el => el.offsetParent !== null);
                      const items = document.querySelectorAll(
                        'a[href], span.repNameLink, [role="link"], [role="treeitem"], [role="tab"], button'
                      ).length;
                      const txtLen = (document.body && document.body.innerText) ? document.body.innerText.trim().length : 0;
                      return { busy, items, txtLen };
                    }"""
                )
                sig = (int(state.get("items", 0)), int(state.get("txtLen", 0)))
                if dbie_wait_iters < 3 and "data.rbi.org.in/dbie" in (getattr(page, "url", "") or "").lower():
                    try:
                        if page.locator("span.repNameLink, table a").count() == 0:
                            dbie_wait_iters += 1
                            prev_sig = sig
                            page.wait_for_timeout(400)
                            continue
                    except Exception:
                        pass
                if not state.get("busy") and sig[0] > 0 and prev_sig == sig:
                    return
                prev_sig = sig
            except Exception:
                return
            try:
                page.wait_for_timeout(350)
            except Exception:
                break

    @staticmethod
    def _extract_page_snapshot(page: Any) -> Dict[str, Any]:
        """Extract visible links, clickable SPA elements, buttons, tabs, search inputs, and pagination controls."""
        return page.evaluate(
            """() => {
              const title = document.title || '';
              const bodyText = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 8000) : '';
              const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                return el.getClientRects().length > 0;
              };
              const getCtx = (el) => {
                const box = el.closest('section, article, li, tr, div');
                return box ? ((box.querySelector('h1,h2,h3,h4,th')?.innerText || '').trim()) : '';
              };

              const links = Array.from(document.querySelectorAll('a[href]')).map(a => ({
                text: (a.innerText || a.getAttribute('title') || a.getAttribute('aria-label') || '').trim(),
                href: a.href || a.getAttribute('href') || '',
                download: a.hasAttribute('download'),
                parentCtx: getCtx(a)
              })).filter(x => x.href && !x.href.startsWith('javascript:') && !x.href.endsWith('#'));

              const skipRe = /^(skip to|login|sign in|sign up|register|cookie|privacy|terms|next|prev|previous|close|ok|cancel|reset|clear)$/i;
              const seenClick = new Set();
              const clickables = [];
              let uid = 0;
              const candEls = document.querySelectorAll(
                'span.repNameLink, [role="link"], [role="treeitem"], [role="tab"], [role="button"], button, a:not([href]), a[href="#"], [onclick], [ng-click], table td span, table td div, [tabindex="0"]'
              );
              for (const el of candEls) {
                if (!isVisible(el)) continue;
                const txt = (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                if (txt.length < 3 || txt.length > 240 || skipRe.test(txt)) continue;
                const tag = el.tagName.toLowerCase();
                const role = (el.getAttribute('role') || '').toLowerCase();
                const st = window.getComputedStyle(el);
                const isInteractive = (
                  tag === 'button' || tag === 'a' ||
                  role === 'link' || role === 'button' || role === 'treeitem' || role === 'tab' ||
                  el.hasAttribute('onclick') || el.hasAttribute('ng-click') ||
                  el.classList.contains('repNameLink') || st.cursor === 'pointer'
                );
                if (!isInteractive) continue;
                const key = `${tag}|${role}|${txt.toLowerCase()}`;
                if (seenClick.has(key)) continue;
                seenClick.add(key);
                uid += 1;
                const uidVal = `rbi-u-${uid}`;
                el.setAttribute('data-rbi-uid', uidVal);
                clickables.push({
                  text: txt,
                  tag,
                  role,
                  uid: uidVal,
                  key,
                  parentCtx: getCtx(el)
                });
                if (clickables.length >= 120) break;
              }

              const controls = Array.from(document.querySelectorAll('button, [role="tab"], [role="button"], summary')).map(el => ({
                text: (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || '').trim(),
                tag: el.tagName.toLowerCase()
              })).filter(x => x.text);
              const hasSearch = !!document.querySelector('input[type="search"], input[name*="search" i], input[placeholder*="search" i], input[aria-label*="search" i]');
              return { title, bodyText, links, clickables, controls, hasSearch };
            }"""
        )

    @staticmethod
    def _infer_format(url: str, file_name: Optional[str] = None) -> str:
        probe = f"{url} {file_name or ''}".lower()
        for ext in ("xlsx", "xls", "csv", "pdf", "docx", "doc", "zip"):
            if re.search(rf"\.{ext}(\b|\?|#|$)", probe):
                return ext.upper()
        return "DETAIL_PAGE"

    def _try_search_field(self, page: Any, publication_title: str) -> bool:
        """Attempt to submit the configured publication title into a visible search box."""
        for sel in (
            "input[type='search']",
            "input[name*='search' i]",
            "input[placeholder*='search' i]",
            "input[aria-label*='search' i]",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.fill(publication_title)
                    loc.press("Enter")
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    return True
            except Exception:
                continue
        return False

    def _try_pagination_next(self, page: Any, hop: int) -> bool:
        """Try Next, Load More, or numbered pagination links."""
        for sel in (
            "a:has-text('Next')",
            "button:has-text('Next')",
            "a[rel='next']",
            "button:has-text('Load More')",
            "a:has-text('Load More')",
            f"a:text-is('{hop + 2}')",
            f"button:text-is('{hop + 2}')",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible() and loc.is_enabled():
                    loc.click(timeout=4000)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    return True
            except Exception:
                continue
        return False

    def _acquire_from_candidate(
        self,
        page: Any,
        context: Any,
        candidate: RankedCandidate,
        publication_title: str,
        trace: DiscoveryTrace,
    ) -> Optional[ExportCaptureResult]:
        """Acquire document bytes from a matched link, detail page, or interactive viewer."""
        if candidate.url and validate_safe_url(candidate.url)[0]:
            if candidate.format in ("XLSX", "XLS", "CSV", "PDF", "ZIP"):
                try:
                    resp = context.request.get(candidate.url, timeout=15000)
                    if resp.status == 200:
                        raw = resp.body()
                        if raw:
                            return ExportCaptureResult(
                                success=True,
                                raw_bytes=raw,
                                file_name=candidate.url.split("/")[-1].split("?")[0] or "document",
                                content_type=(resp.headers or {}).get("content-type"),
                                http_status=resp.status,
                                mechanism="DIRECT_CONTEXT_FETCH",
                                viewer_url=candidate.url,
                            )
                except Exception:
                    pass

            # Navigate to detail page / viewer and try export controls or direct doc links inside it
            try:
                page.goto(candidate.url, wait_until="domcontentloaded", timeout=15000)
                trace.discovery_paths_inspected.append(f"detail:{candidate.url}")
                exp_res = ReportViewerHandler.find_and_export(page, timeout_ms=10000)
                if exp_res.success:
                    return exp_res
                snap = self._extract_page_snapshot(page)
                inner_cands = [
                    {
                        "title": ln["text"] or ln["href"],
                        "url": ln["href"],
                        "format": self._infer_format(ln["href"]),
                        "parent_context": candidate.title,
                    }
                    for ln in snap.get("links", [])
                    if self._infer_format(ln["href"]) in ("XLSX", "XLS", "CSV", "PDF")
                ]
                if inner_cands:
                    ranked_inner, _ = CandidateRankingService.rank(publication_title, inner_cands)
                    best_inner = ranked_inner[0]
                    resp = context.request.get(best_inner.url, timeout=15000)
                    if resp.status == 200 and resp.body():
                        return ExportCaptureResult(
                            success=True,
                            raw_bytes=resp.body(),
                            file_name=best_inner.url.split("/")[-1].split("?")[0],
                            content_type=(resp.headers or {}).get("content-type"),
                            http_status=resp.status,
                            mechanism="DETAIL_PAGE_LINK",
                            viewer_url=candidate.url,
                        )
            except Exception as exc:
                return ExportCaptureResult(success=False, failure_reason=str(exc), viewer_url=candidate.url)
        return None

    def _click_interactive_candidate(
        self,
        page: Any,
        context: Any,
        candidate: RankedCandidate,
        trace: DiscoveryTrace,
        clicked_keys: Set[str],
    ) -> Tuple[Optional[ExportCaptureResult], Any]:
        """Click an SPA/non-href interactive element and capture download, popup viewer, or subtree."""
        click_key = (candidate.selector_hint or candidate.title).lower()
        if click_key in clicked_keys:
            return None, page
        clicked_keys.add(click_key)

        before_pages = set(getattr(context, "pages", []) or [])
        loc = None
        if candidate.selector_hint:
            try:
                cand_loc = page.locator(f"[data-rbi-uid='{candidate.selector_hint}']").first
                if cand_loc.count() > 0 and cand_loc.is_visible():
                    loc = cand_loc
            except Exception:
                pass
        if loc is None:
            try:
                cand_loc = page.get_by_text(candidate.title, exact=True).first
                if cand_loc.count() > 0 and cand_loc.is_visible():
                    loc = cand_loc
            except Exception:
                pass
        if loc is None:
            return ExportCaptureResult(success=False, failure_reason=f"Interactive element '{candidate.title}' is no longer visible."), page

        trace.discovery_paths_inspected.append(f"click:{candidate.title}")
        popups: List[Any] = []

        def _on_pop(p: Any) -> None:
            popups.append(p)

        page.on("popup", _on_pop)
        try:
            # First try direct download/XHR/Blob triggered by the click itself
            cap = DocumentExportHandler.trigger_and_capture(
                page,
                lambda: loc.click(timeout=5000),
                timeout_ms=6000,
            )
            if cap.success and cap.raw_bytes:
                return cap, page
        finally:
            try:
                page.remove_listener("popup", _on_pop)
            except Exception:
                pass

        # Check if a popup or new tab opened (report viewer)
        after_pages = [p for p in (getattr(context, "pages", []) or []) if p not in before_pages]
        target_pg = popups[-1] if popups else (after_pages[-1] if after_pages else page)
        if target_pg is not page:
            trace.discovery_paths_inspected.append(f"popup:{getattr(target_pg, 'url', 'new_tab')}")
        self._wait_for_spa_content_ready(target_pg, timeout_ms=8000)

        # Try export controls on the active/popup viewer page
        exp_res = ReportViewerHandler.find_and_export(target_pg, timeout_ms=12000)
        if exp_res.success and exp_res.raw_bytes:
            return exp_res, target_pg
        return None, target_pg

    def discover_and_acquire(
        self,
        page: Any,
        context: Any,
        starting_url: str,
        publication_title: str,
        progress_callback: Optional[Callable[[str], None]] = None,
        endpoint_scoped: bool = False,
        target_scope: Optional[Any] = None,
    ) -> DiscoveryTrace:
        """Execute deep multi-level interactive discovery starting at starting_url."""
        from urllib.parse import unquote

        def _emit(st: str) -> None:
            if progress_callback:
                try:
                    progress_callback(st)
                except Exception:
                    pass

        trace = DiscoveryTrace(starting_url=starting_url, publication_title=publication_title)
        DocumentExportHandler.install_blob_hook(context)

        registry = VisitedPageRegistry()
        graph = NavigationGraph(registry=registry)
        graph.add_destination(starting_url, "Start", depth=0, via_action="initial", score=1.0)

        pages_checked = 0
        search_tried = False
        clicked_keys: Set[str] = set()

        while pages_checked < self.max_pages:
            node = graph.pop_next()
            if not node:
                break
            if node.depth > self.max_depth:
                continue

            if not validate_safe_url(node.url)[0]:
                registry.mark_visited(node.url)
                continue

            try:
                if pages_checked > 0 or normalize_url(getattr(page, "url", "")) != normalize_url(node.url):
                    page.goto(node.url, wait_until="domcontentloaded", timeout=15000)
                self._wait_for_spa_content_ready(page)
            except Exception as exc:
                registry.mark_visited(node.url)
                trace.failure_reason = f"Navigation error at {node.url}: {exc}"
                continue

            pages_checked += 1
            trace.discovery_paths_inspected.append(node.url)
            _emit("INSPECTING_PAGE")
            snap = self._extract_page_snapshot(page)
            registry.mark_visited(node.url, dom_text=snap.get("bodyText", ""), title=snap.get("title", ""))

            # Inspect current page + pagination hops (do NOT skip pagination just because page 1 has unrelated links)
            for hop in range(self.max_pagination_hops):
                if hop > 0:
                    self._wait_for_spa_content_ready(page, timeout_ms=4000)
                    snap = self._extract_page_snapshot(page)
                    if registry.is_dom_seen(snap.get("bodyText", "")) and hop > 1:
                        break

                raw_cands: List[Dict[str, Any]] = []
                for ln in snap.get("links", []):
                    if not ln.get("text") and not ln.get("href"):
                        continue
                    fmt = self._infer_format(ln["href"])
                    raw_cands.append(
                        {
                            "title": ln["text"] or ln["href"],
                            "url": ln["href"],
                            "format": fmt,
                            "parent_context": ln.get("parentCtx", ""),
                            "action_type": "link",
                        }
                    )
                    if ln["text"]:
                        trace.candidate_titles_found.append(ln["text"])

                for cl in snap.get("clickables", []):
                    if not cl.get("text"):
                        continue
                    raw_cands.append(
                        {
                            "title": cl["text"],
                            "url": getattr(page, "url", node.url),
                            "format": "REPORT_VIEWER",
                            "parent_context": cl.get("parentCtx", ""),
                            "action_type": "clickable",
                            "selector_hint": cl.get("uid"),
                        }
                    )
                    trace.candidate_titles_found.append(cl["text"])

                # Deduplicate candidates before ranking
                dedup_cands: List[Dict[str, Any]] = []
                seen_cand_keys: Set[Tuple[str, str, str]] = set()
                for rc in raw_cands:
                    ck = (
                        (rc.get("title") or "").strip().lower(),
                        (rc.get("url") or "").strip().lower(),
                        (rc.get("action_type") or "").strip().lower(),
                    )
                    if ck not in seen_cand_keys:
                        seen_cand_keys.add(ck)
                        dedup_cands.append(rc)

                ranked, ambiguous = CandidateRankingService.rank(publication_title, dedup_cands)
                matched = [r for r in ranked if r.match_result.matched]

                if matched:
                    best = matched[0]
                    _emit("CANDIDATE_FOUND")
                    trace.selected_candidate = best.title
                    trace.selection_reason = best.match_result.reason
                    if ambiguous and best.match_result.needs_review:
                        trace.final_status = "NEEDS_REVIEW"
                        trace.failure_reason = f"Multiple plausible publications matched '{publication_title}'."
                        return trace

                    if best.action_type == "clickable":
                        _emit("OPENING_REPORT_VIEWER")
                        cap, active_pg = self._click_interactive_candidate(page, context, best, trace, clicked_keys)
                        new_url = getattr(active_pg, "url", "") or ""
                        if (not cap or not cap.success) and new_url and not registry.is_visited(new_url):
                            graph.add_destination(
                                new_url,
                                best.title,
                                depth=node.depth + 1,
                                parent_url=node.url,
                                via_action="spa_folder",
                                score=max(0.25, best.match_result.score),
                            )
                        page = active_pg
                    else:
                        _emit("EXPORTING_DOCUMENT")
                        cap = self._acquire_from_candidate(page, context, best, publication_title, trace)

                    if cap and cap.success and cap.raw_bytes:
                        _emit("DOWNLOAD_COMPLETED")
                        _emit("VALIDATING_DOCUMENT")
                        val = self.validator.validate_and_hash_bytes(
                            cap.raw_bytes,
                            mime_type=cap.content_type,
                            filename=cap.file_name,
                        )
                        trace.acquisition_method = cap.mechanism
                        trace.document_format = val.artifact_type
                        trace.byte_size = len(cap.raw_bytes)
                        trace.raw_bytes = cap.raw_bytes
                        if val.valid:
                            trace.validation_result = "VALID"
                            trace.sha256 = val.sha256
                            trace.final_status = "BASELINE_ESTABLISHED"
                            return trace
                        trace.validation_result = f"INVALID: {val.error}"
                        trace.final_status = "INVALID_ARTIFACT"
                        trace.failure_reason = val.error or "Downloaded document failed validation."
                        return trace
                    if cap and cap.failure_reason:
                        trace.failure_reason = cap.failure_reason

                # Explore relevant unclicked SPA category/tree clickables if no direct match yet
                if raw_cands and not matched:
                    _emit("CANDIDATE_REJECTED")
                url_ctx_tokens = PublicationTitleMatcher._specific_tokens(
                    PublicationTitleMatcher.expand_abbreviations(
                        PublicationTitleMatcher.normalize_text(f"{unquote(starting_url)} {publication_title}")
                    )
                )
                skip_folder_kw = ("subscribe", "contact", "feedback", "faq", "sitemap", "disclaimer", "privacy", "youtube", "skip to main")

                def _is_relevant_spa_folder(rc: RankedCandidate) -> bool:
                    if rc.action_type != "clickable":
                        return False
                    if (rc.selector_hint or rc.title).lower() in clicked_keys:
                        return False
                    t_low = rc.title.lower()
                    if any(sk in t_low for sk in skip_folder_kw):
                        return False
                    if rc.match_result.score >= 0.25:
                        return True
                    cand_toks = PublicationTitleMatcher._specific_tokens(
                        PublicationTitleMatcher.expand_abbreviations(PublicationTitleMatcher.normalize_text(rc.title))
                    )
                    return bool(cand_toks & url_ctx_tokens)

                req_tbl_for_sec = PublicationTitleMatcher._extract_table_number(publication_title)
                req_sec_num = req_tbl_for_sec.split(".")[0] if req_tbl_for_sec and "." in req_tbl_for_sec else None

                def _folder_priority(rc: RankedCandidate) -> float:
                    t_low = rc.title.lower()
                    p = rc.match_result.score
                    if req_sec_num and re.search(rf"\bsection\s*{re.escape(req_sec_num)}\b", t_low):
                        p += 5.0
                    elif req_sec_num and re.search(r"\bsection\s*\d+\b", t_low):
                        p -= 2.0
                    if "historical" in t_low or "time series" in t_low or "notes on" in t_low:
                        p -= 1.5
                    return p

                rel_clickables = sorted([r for r in ranked if _is_relevant_spa_folder(r)], key=_folder_priority, reverse=True)
                if endpoint_scoped or target_scope is not None:
                    # Endpoint-first publication-scoped mode: NEVER click unrelated SPA folders
                    rel_clickables = [r for r in rel_clickables if r.match_result.matched]
                for rel_cl in rel_clickables[:3]:
                    _emit("EXPLORING_SECTION")
                    _emit("INSPECTING_NESTED_LISTING")
                    cap_cl, active_pg = self._click_interactive_candidate(page, context, rel_cl, trace, clicked_keys)
                    if cap_cl and cap_cl.success and cap_cl.raw_bytes and rel_cl.match_result.matched:
                        val = self.validator.validate_and_hash_bytes(
                            cap_cl.raw_bytes,
                            mime_type=cap_cl.content_type,
                            filename=cap_cl.file_name,
                        )
                        trace.selected_candidate = rel_cl.title
                        trace.acquisition_method = cap_cl.mechanism
                        trace.document_format = val.artifact_type
                        trace.byte_size = len(cap_cl.raw_bytes)
                        trace.raw_bytes = cap_cl.raw_bytes
                        if val.valid:
                            trace.validation_result = "VALID"
                            trace.sha256 = val.sha256
                            trace.final_status = "BASELINE_ESTABLISHED"
                            return trace
                    new_url = getattr(active_pg, "url", "") or ""
                    if new_url and not registry.is_visited(new_url):
                        graph.add_destination(
                            new_url,
                            rel_cl.title,
                            depth=node.depth + 1,
                            parent_url=node.url,
                            via_action="spa_folder",
                            score=max(0.25, rel_cl.match_result.score),
                        )
                    page = active_pg

                # Enqueue only relevant unvisited navigation links (avoid unrestricted portal crawling)
                if not endpoint_scoped and target_scope is None:
                    base_host = urlparse(starting_url).netloc.lower()
                    nav_chrome_skip = (
                        "skip to", "subscribe", "subscription", "about us", "contact", "feedback",
                        "faq", "sitemap", "disclaimer", "privacy", "login", "register", "home",
                        "indicators", "dashboard", "youtube", "twitter", "facebook",
                    )
                    for ln in snap.get("links", []):
                        href = ln.get("href", "")
                        if not href:
                            continue
                        ln_txt = (ln.get("text") or "").strip()
                        ln_low = ln_txt.lower()
                        if ln_low and any(sk == ln_low or sk in ln_low for sk in nav_chrome_skip):
                            continue
                        link_host = urlparse(href).netloc.lower()
                        m_res = PublicationTitleMatcher.match(publication_title, ln_txt, ln.get("parentCtx", ""))
                        ln_toks = PublicationTitleMatcher._specific_tokens(
                            PublicationTitleMatcher.expand_abbreviations(PublicationTitleMatcher.normalize_text(ln_txt))
                        )
                        is_same_host = link_host == base_host
                        is_official_repo = (
                            not is_same_host
                            and (m_res.score >= 0.40 or (bool(ln_toks & url_ctx_tokens) and any(k in href.lower() for k in ("repo", "catalog", "archive", "docs", "data.", "api."))))
                        )
                        if not is_same_host and not is_official_repo:
                            continue
                        if self._infer_format(href) == "DETAIL_PAGE":
                            graph.add_destination(
                                href,
                                ln_txt or href,
                                depth=node.depth + 1,
                                parent_url=node.url,
                                via_action="nav" if is_same_host else "external_repo",
                                score=max(0.05, m_res.score),
                            )

                # If no match on this page, try pagination before leaving this node
                if not self._try_pagination_next(page, hop):
                    break

            # Try search box once if present and no match found yet (disabled in endpoint-scoped mode)
            if not endpoint_scoped and target_scope is None and not search_tried and snap.get("hasSearch"):
                search_tried = True
                if self._try_search_field(page, publication_title):
                    trace.discovery_paths_inspected.append(f"search:{publication_title}")
                    s_snap = self._extract_page_snapshot(page)
                    s_cands = [
                        {
                            "title": ln["text"] or ln["href"],
                            "url": ln["href"],
                            "format": self._infer_format(ln["href"]),
                            "parent_context": ln.get("parentCtx", ""),
                        }
                        for ln in s_snap.get("links", [])
                    ]
                    s_ranked, _ = CandidateRankingService.rank(publication_title, s_cands)
                    s_matched = [r for r in s_ranked if r.match_result.matched]
                    if s_matched:
                        best = s_matched[0]
                        trace.selected_candidate = best.title
                        trace.selection_reason = f"Search result: {best.match_result.reason}"
                        cap = self._acquire_from_candidate(page, context, best, publication_title, trace)
                        if cap and cap.success and cap.raw_bytes:
                            val = self.validator.validate_and_hash_bytes(
                                cap.raw_bytes,
                                mime_type=cap.content_type,
                                filename=cap.file_name,
                            )
                            trace.acquisition_method = cap.mechanism
                            trace.document_format = val.artifact_type
                            trace.byte_size = len(cap.raw_bytes)
                            trace.raw_bytes = cap.raw_bytes
                            if val.valid:
                                trace.validation_result = "VALID"
                                trace.sha256 = val.sha256
                                trace.final_status = "BASELINE_ESTABLISHED"
                                return trace
                            trace.validation_result = f"INVALID: {val.error}"
                            trace.final_status = "INVALID_ARTIFACT"
                            trace.failure_reason = val.error
                            return trace

        if pages_checked >= self.max_pages and graph.pop_next() is not None:
            trace.final_status = "DISCOVERY_INCOMPLETE"
            trace.failure_reason = (
                f"Discovery limit reached after inspecting {pages_checked} page(s); "
                "remaining accessible branches were not exhausted."
            )
            return trace

        if not trace.failure_reason:
            trace.failure_reason = (
                f"No matching publication found for '{publication_title}' "
                f"after inspecting {pages_checked} accessible page(s)."
            )
        trace.final_status = "DISCOVERY_FAILED"
        return trace
