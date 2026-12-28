"""Central Electricity Authority (CEA) Discovery and Acquisition Adapter.

Handles https://cea.nic.in/ reports (Power Supply Position - Energy/Peak,
Installed Capacity, General Review) without routing through MOSPI taxonomy.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.discovery import PublicationFamilyMatcher, parse_period_and_years
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)

CEA_HOME_URL = "https://cea.nic.in/?lang=en"
_OBSOLETE_CEA_PATHS = (
    "/power-supply",
    "/installed-capacity-report",
    "/general-review-report",
)


class CEADiscoveryAdapter(BaseDiscoveryAdapter):
    """Source-specific discovery and acquisition adapter for CEA (cea.nic.in)."""

    discovery_method = "CEA_ADAPTER"

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        url = ""
        name = ""
        org = ""
        if isinstance(url_or_source, str):
            url = url_or_source
        elif hasattr(url_or_source, "monitoring_endpoint_url"):
            url = (
                getattr(url_or_source, "monitoring_endpoint_url", "")
                or getattr(url_or_source, "website_url", "")
                or ""
            )
            name = getattr(url_or_source, "table_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""
        elif isinstance(url_or_source, Source):
            url = getattr(url_or_source, "source_url", "") or ""
            name = getattr(url_or_source, "source_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""

        if "cea.nic.in" in url.lower():
            return True
        if "central electricity authority" in f"{name} {org}".lower():
            return True
        return False

    def _resolve_cea_report_url_from_home(self, target_hint: str) -> Optional[str]:
        """Fetch CEA homepage and locate the current official dashboardView URL matching target_hint."""
        try:
            self.diagnostics.record_request(CEA_HOME_URL, method="GET")
            resp = self.http_client.get(CEA_HOME_URL)
            if resp.status_code != 200:
                return None
            soup = BeautifulSoup(resp.text, "html.parser")
            best_url: Optional[str] = None
            best_score = 0.0
            for a in soup.find_all("a", href=True):
                href = (a.get("href") or "").strip()
                if "dashboardView" not in href and "reports/" not in href:
                    continue
                label = " ".join(a.get_text(" ", strip=True).split())
                if not label:
                    continue
                m = PublicationFamilyMatcher.match_candidate(target_hint, label, href)
                score = m.confidence_score if m.is_match else 0.0
                if label.lower() in target_hint.lower() or target_hint.lower() in label.lower():
                    score = max(score, 0.90)
                if score > best_score:
                    best_score = score
                    best_url = urljoin(CEA_HOME_URL, href)
            return best_url
        except Exception as exc:
            logger.debug("CEA homepage URL resolution failed: %s", exc)
            return None

    def _extract_cea_candidates(self, html: str, page_url: str) -> List[Dict[str, Any]]:
        """Extract report download rows from CEA dashboardView HTML tables."""
        soup = BeautifulSoup(html, "html.parser")
        candidates: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()

        for tr in soup.select("table tr"):
            cells = [" ".join(td.get_text(" ", strip=True).split()) for td in tr.find_all(["td", "th"])]
            links = tr.find_all("a", href=True)
            if not links:
                continue

            row_label = ""
            row_period = ""
            for cell in cells:
                if re.match(r"^\d{4}-\d{2}$", cell) or re.match(r"^\d{4}-\d{4}$", cell):
                    row_period = cell
                elif len(cell) > 4 and not cell.isdigit() and not cell.startswith("("):
                    if not row_label:
                        row_label = cell

            for a in links:
                href = (a.get("href") or "").strip()
                if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                    continue
                href_l = href.lower()
                is_doc = any(
                    tok in href_l
                    for tok in (
                        "/download-pdf/",
                        "/download-excel/",
                        "monthly-pdf",
                        ".pdf",
                        ".xlsx",
                        ".xls",
                    )
                )
                if not is_doc:
                    continue
                full_url = urljoin(page_url, href)
                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)

                link_txt = " ".join(a.get_text(" ", strip=True).split())
                title_parts = [p for p in (row_label or link_txt, row_period) if p]
                title = " ".join(title_parts).strip() or "CEA Report"
                file_type = "XLSX" if ("excel" in href_l or ".xls" in href_l) else "PDF"
                _, sy, ey = parse_period_and_years(title, full_url)
                candidates.append({
                    "title": title,
                    "document_url": full_url,
                    "period": row_period or None,
                    "year": ey or sy,
                    "file_type": file_type,
                })
        return candidates

    def discover(self) -> DiscoveryResult:
        url = self.target_url or CEA_HOME_URL
        pub_target = (getattr(self.hbs_table, "publication_target", None) or "").strip()
        pub_section = (getattr(self.hbs_table, "publication_section", None) or "").strip()
        table_name = (getattr(self.hbs_table, "table_name", None) or "").strip()
        effective_target = pub_target or pub_section or table_name or "Power Supply Position"

        # Correct known obsolete 404 CEA paths before hitting 404 repeatedly
        parsed_path = urlparse(url).path.lower().rstrip("/")
        if any(parsed_path == p or parsed_path.startswith(p + "/") for p in _OBSOLETE_CEA_PATHS):
            resolved = self._resolve_cea_report_url_from_home(
                f"{pub_target} {pub_section} {table_name}".strip()
            )
            if resolved:
                url = resolved

        try:
            self.diagnostics.record_request(url, method="GET")
            resp = self.http_client.get(url)
            if resp.status_code == 404:
                resolved = self._resolve_cea_report_url_from_home(
                    f"{pub_target} {pub_section} {table_name}".strip()
                )
                if resolved and resolved != url:
                    url = resolved
                    self.diagnostics.record_request(url, method="GET")
                    resp = self.http_client.get(url)

            if resp.status_code != 200:
                self.diagnostics.failure_reason = f"CEA endpoint returned HTTP {resp.status_code}."
                return DiscoveryResult(
                    success=False,
                    status="SOURCE_UNAVAILABLE",
                    diagnostics=self.diagnostics,
                    remarks=f"SOURCE_UNAVAILABLE: HTTP {resp.status_code} from {url}",
                    discovery_method=self.discovery_method,
                )

            candidates = self._extract_cea_candidates(resp.text, url)
            self.diagnostics.candidates_discovered = len(candidates)
            if not candidates:
                self.diagnostics.failure_reason = "No downloadable CEA report candidates found."
                return DiscoveryResult(
                    success=False,
                    status="TARGET_NOT_FOUND",
                    diagnostics=self.diagnostics,
                    remarks="No downloadable CEA report candidates found.",
                    discovery_method=self.discovery_method,
                )

            # Prefer matching candidates; keep table identity separate while allowing close title variations
            matched: List[Dict[str, Any]] = []
            for c in candidates:
                m = PublicationFamilyMatcher.match_candidate(effective_target, c["title"], c["document_url"])
                if not m.is_match and table_name:
                    m2 = PublicationFamilyMatcher.match_candidate(table_name, c["title"], c["document_url"])
                    if m2.is_match:
                        m = m2
                if m.is_match:
                    c["confidence_score"] = m.confidence_score
                    c["year"] = c.get("year") or m.extracted_year
                    c["period"] = c.get("period") or m.extracted_period
                    matched.append(c)

            pool = matched if matched else candidates
            pool.sort(
                key=lambda x: (
                    1 if x.get("file_type") == "XLSX" else 0,
                    1 if "/download-" in (x.get("document_url") or "").lower() else 0,
                    int(x.get("year") or 0),
                    str(x.get("period") or ""),
                    float(x.get("confidence_score") or 0.0),
                ),
                reverse=True,
            )
            for chosen in pool[:5]:
                doc_url = chosen["document_url"]
                self.diagnostics.selected_candidate_url = doc_url

                self.diagnostics.record_request(doc_url, method="GET")
                doc_resp = self.http_client.get(doc_url)
                if doc_resp.status_code != 200 or not doc_resp.content:
                    continue

                raw_bytes = doc_resp.content
                ctype = (doc_resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype or raw_bytes[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
                    continue

                sha = calculate_sha256(raw_bytes)
                chosen["artifact_type"] = chosen["file_type"]
                chosen["file_hash"] = sha
                return DiscoveryResult(
                    success=True,
                    status="SUCCESS",
                    selected_candidate=chosen,
                    document_url=doc_url,
                    raw_content=raw_bytes,
                    candidates=pool[:10],
                    diagnostics=self.diagnostics,
                    remarks=f"Acquired CEA report '{chosen['title']}' ({len(raw_bytes)} bytes).",
                    discovery_method=self.discovery_method,
                )

            self.diagnostics.failure_reason = "CEA candidates did not yield a valid non-HTML report document."
            return DiscoveryResult(
                success=False,
                status="INVALID_ARTIFACT",
                diagnostics=self.diagnostics,
                remarks="INVALID_ARTIFACT: Expected PDF/Excel report from CEA, received HTML or empty response.",
                discovery_method=self.discovery_method,
            )
        except Exception as exc:
            self.diagnostics.failure_reason = f"CEA discovery failed: {exc}"
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )
