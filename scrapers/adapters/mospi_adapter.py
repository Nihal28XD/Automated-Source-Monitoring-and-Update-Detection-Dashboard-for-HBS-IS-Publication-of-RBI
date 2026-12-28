"""MOSPI-specific publication discovery adapter for JavaScript SPA and REST API integration."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.discovery import (
    filter_and_validate_candidates,
    parse_period_and_years,
    rank_and_select_latest_candidate,
)
from scrapers.http_client import ProductionHTTPClient
from services.metadata_service import MetadataService
from utils.exceptions import AccessDeniedError

logger = logging.getLogger(__name__)

MOSPI_BASE_URL = "https://www.mospi.gov.in"
MOSPI_API_BASE_URL = "https://www.mospi.gov.in/api"


class MOSPIDiscoveryAdapter(BaseDiscoveryAdapter):
    """Adapter for discovering publications and direct documents from MOSPI REST APIs."""

    def __init__(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        target_url: Optional[str] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        api_base_url: str = MOSPI_API_BASE_URL,
        base_url: str = MOSPI_BASE_URL,
        **kwargs: Any,
    ) -> None:
        super().__init__(source, hbs_table=hbs_table, target_url=target_url, http_client=http_client, **kwargs)
        self.api_base_url = api_base_url.rstrip("/")
        self.base_url = base_url.rstrip("/")
        self._categories_cache: Optional[List[Dict[str, Any]]] = None
        self._metadata_service = MetadataService()

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Return True if URL or Source belongs to MOSPI."""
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

        url_lower = url.lower()
        text = f"{name} {org}".lower()

        # Never route non-MOSPI agencies (e.g., CEA, MoRTH, PMGSY, RBI) through MOSPI taxonomy
        if any(dom in url_lower for dom in ("cea.nic.in", "morth.", "pmgsy.", "rbi.org.in", "niryat.gov.in")):
            return False
        if any(non_mospi in text for non_mospi in ("central electricity authority", "road transport", "pmgsy", "reserve bank")):
            return False

        if "mospi.gov.in" in url_lower or "mospi.nic.in" in url_lower:
            return True

        if "mospi" in text or "ministry of statistics" in text:
            return True

        return False

    def discover(self) -> DiscoveryResult:
        """Execute structured discovery workflow for MOSPI."""
        endpoint = (self.target_url or "").lower()

        try:
            # Case 1: Product / Data endpoint (e.g., /product/more/6-Data)
            if "product/more" in endpoint or "product-data" in endpoint:
                return self._discover_product_data()

            # Case 2: Publications and Reports listing (e.g., /publications-reports or default)
            pub_res = self._discover_publications_reports()
            if pub_res.success:
                return pub_res

            # Fallback for MoSPI homepage/root URL when target/section belongs to Product Data (e.g. Data / GSVA / SDP)
            if "publications-reports" not in endpoint:
                prod_res = self._discover_product_data()
                if prod_res.success:
                    return prod_res

            return pub_res

        except Exception as exc:
            self.logger.exception("MOSPI discovery unexpected failure: %s", exc)
            self.diagnostics.failure_reason = f"EXCEPTION: {exc}"
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=self.diagnostics,
                remarks=f"MOSPI discovery failed with error: {exc}",
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Case 1: Product / Data Discovery (e.g. State Domestic Product Tables 021-052)
    # ─────────────────────────────────────────────────────────────────────────

    def _discover_product_data(self) -> DiscoveryResult:
        """Discover documents from MOSPI product/get-product-data endpoint."""
        product_id = self._extract_product_id(self.target_url) or 6
        api_url = f"{self.api_base_url}/product/get-product-data"
        payload = {"product_id": product_id, "lang": "en"}

        resp_json = self._post_json(api_url, payload)
        self.diagnostics.pages_examined += 1

        if not resp_json:
            if self.diagnostics.failure_reason == "ACCESS_RESTRICTED":
                return DiscoveryResult(
                    success=False,
                    status="ACCESS_DENIED",
                    diagnostics=self.diagnostics,
                    remarks=f"ACCESS_RESTRICTED: MOSPI product endpoint returned HTTP 403 Forbidden ({api_url}).",
                )
            self.diagnostics.failure_reason = "BROWSER_REQUIRED"
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks="BROWSER_REQUIRED: MOSPI product endpoint failed to return data via API; page requires browser execution.",
            )

        data = resp_json.get("data", {})
        if not isinstance(data, dict):
            self.diagnostics.failure_reason = "DYNAMIC_PAGE_UNRESOLVED"
            return DiscoveryResult(
                success=False,
                status="DYNAMIC_PAGE_UNRESOLVED",
                diagnostics=self.diagnostics,
                remarks="DYNAMIC_PAGE_UNRESOLVED: Invalid data payload received from MOSPI product endpoint.",
            )

        more_tab = data.get("more_tab_data", {})
        more_data = more_tab.get("more_data", []) if isinstance(more_tab, dict) else []
        more_docs = more_tab.get("more_documents", []) if isinstance(more_tab, dict) else []
        all_items = more_data + more_docs

        if not all_items:
            self.diagnostics.failure_reason = "EMPTY_RESULTS"
            return DiscoveryResult(
                success=False,
                status="EMPTY_RESULTS",
                diagnostics=self.diagnostics,
                remarks="EMPTY_RESULTS: MOSPI product endpoint returned 0 items in more_tab_data.",
            )

        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)

        candidates: List[Dict[str, Any]] = []
        for item in all_items:
            cand = self._parse_product_item(item)
            if cand:
                candidates.append(cand)

        self.diagnostics.candidates_found = len(candidates)

        # Match target strictly
        matched_candidates = [
            c for c in candidates
            if self.is_strict_target_match(c["title"], pub_target, pub_keywords, pub_exclude)
        ]

        if not matched_candidates and pub_target:
            self.diagnostics.failure_reason = "TARGET_NOT_FOUND"
            return DiscoveryResult(
                success=False,
                status="TARGET_NOT_FOUND",
                candidates=candidates,
                diagnostics=self.diagnostics,
                remarks=f"TARGET_NOT_FOUND: Configured publication target '{pub_target}' was not matched among {len(candidates)} product items.",
            )

        if not matched_candidates:
            self.diagnostics.failure_reason = "EMPTY_RESULTS"
            return DiscoveryResult(
                success=False,
                status="EMPTY_RESULTS",
                candidates=candidates,
                diagnostics=self.diagnostics,
                remarks="EMPTY_RESULTS: No matching candidates found for product data.",
            )

        # Narrow down multiple matching product items using table_name context (e.g. GSVA/NSVA vs old 1993-2005 NSDP/GSDP)
        if len(matched_candidates) > 1:
            tbl_name_l = (getattr(self.hbs_table, "table_name", None) or "").lower()
            if any(k in tbl_name_l for k in ("value added", "gsva", "nsva")):
                gsva_cands = [
                    c for c in matched_candidates
                    if any(k in ((c.get("title") or "") + " " + (c.get("category") or "")).lower() for k in ("gsva", "nsva", "value added"))
                ]
                if gsva_cands:
                    matched_candidates = gsva_cands
            else:
                # Prefer current non-archived XLSX series over legacy 1993-2005 series if available
                current_cands = [
                    c for c in matched_candidates
                    if not any(old_yr in ((c.get("title") or "") + " " + (c.get("category") or "")).lower() for old_yr in ("1993-94", "1999-2000", "2004-05"))
                ]
                if current_cands:
                    matched_candidates = current_cands

        selected = self._select_best_candidate(matched_candidates)
        self.diagnostics.selected_candidate = selected
        self.diagnostics.resolved_document_url = selected.get("document_url")

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=matched_candidates,
            selected_candidate=selected,
            document_url=selected.get("document_url"),
            diagnostics=self.diagnostics,
            remarks=f"Discovered document via MOSPI product data API: {selected.get('title')}",
        )

    def _extract_product_id(self, url: Optional[str]) -> Optional[int]:
        """Extract product ID integer from URL path (e.g. /product/more/6-Data -> 6)."""
        if not url:
            return None
        m = re.search(r"/product/more/(\d+)", url)
        if m:
            return int(m.group(1))
        m2 = re.search(r"product_id=(\d+)", url)
        if m2:
            return int(m2.group(1))
        return None

    def _parse_product_item(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Parse raw product row into normalized candidate dictionary."""
        filename = item.get("filename") or ""
        title = item.get("title") or filename or item.get("category") or ""
        category = item.get("category") or ""

        file_obj = item.get("file_one") or item.get("file_two") or item.get("file_three")
        file_path = ""
        if isinstance(file_obj, dict):
            file_path = file_obj.get("path") or ""
        elif item.get("file_url"):
            file_path = str(item.get("file_url"))

        if not file_path:
            return None

        doc_url = self.resolve_url(self.base_url, file_path)
        clean_title_str = self.clean_text(f"{filename} {category}").strip()
        period_str, s_yr, e_yr = parse_period_and_years(clean_title_str, doc_url)

        return {
            "title": clean_title_str,
            "url": doc_url,
            "document_url": doc_url,
            "category": category,
            "period": period_str,
            "start_year": s_yr,
            "end_year": e_yr,
            "year": e_yr or s_yr,
            "raw_item": item,
            "discovery_method": "MOSPI_PRODUCT_API",
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Case 2: Publications and Reports Discovery (ASI, EnviStats, etc.)
    # ─────────────────────────────────────────────────────────────────────────

    def _discover_publications_reports(self) -> DiscoveryResult:
        """Discover publications using category navigation and paginated list queries."""
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)

        category_id: Optional[str] = None
        sub_category_id: Optional[str] = None

        # Step 1: Multi-step category/subcategory navigation
        if pub_section:
            categories = self._fetch_categories()
            if categories is None:
                # If category endpoint is completely unreachable / blocked
                self.diagnostics.failure_reason = "BROWSER_REQUIRED"
                return DiscoveryResult(
                    success=False,
                    status="BROWSER_REQUIRED",
                    diagnostics=self.diagnostics,
                    remarks="BROWSER_REQUIRED: MOSPI category API unreachable; browser execution is required.",
                )

            matched_cat, matched_sub = self._match_category(categories, pub_section)
            if matched_cat:
                category_id = matched_cat.get("id")
                if matched_sub:
                    sub_category_id = matched_sub.get("id")
                self.logger.info("MOSPI category matched: '%s' -> %s", pub_section, category_id)
            elif not any(term in pub_section.lower() for term in ["publications/reports", "publications", "reports", "all"]):
                # Explicit section configured but not found in MOSPI category taxonomy
                self.diagnostics.failure_reason = "SECTION_NOT_FOUND"
                return DiscoveryResult(
                    success=False,
                    status="SECTION_NOT_FOUND",
                    diagnostics=self.diagnostics,
                    remarks=f"SECTION_NOT_FOUND: Configured publication section '{pub_section}' was not found in MOSPI category taxonomy.",
                )

        # Step 2: Paginated Publication List Traversal
        search_terms_to_try: List[str] = []
        if not category_id and pub_target:
            search_terms_to_try.append(pub_target)
            prefix = pub_target.split(":")[0].strip()
            if prefix and prefix.lower() != pub_target.lower():
                search_terms_to_try.append(prefix)
            first_word = prefix.split()[0] if prefix else ""
            if first_word and len(first_word) >= 2 and first_word.lower() not in (s.lower() for s in search_terms_to_try):
                search_terms_to_try.append(first_word)
        else:
            search_terms_to_try.append("")

        candidates: List[Dict[str, Any]] = []
        for search_term in search_terms_to_try:
            page = 1
            max_pages = 5
            while page <= max_pages:
                list_url = f"{self.api_base_url}/publications-reports/get-web-publications-report-list"
                payload: Dict[str, Any] = {
                    "page_no": page,
                    "page_size": 10,
                    "category_id": category_id or "",
                    "sub_category_id": sub_category_id or "",
                    "search_term": search_term,
                    "data_source": "web",
                    "sort_field": "published_year",
                    "sort_order": "DESC",
                }

                resp = self._post_json(list_url, payload)
                self.diagnostics.pages_examined += 1

                if not resp:
                    if page == 1 and not candidates:
                        if self.diagnostics.failure_reason == "ACCESS_RESTRICTED":
                            return DiscoveryResult(
                                success=False,
                                status="ACCESS_DENIED",
                                diagnostics=self.diagnostics,
                                remarks=f"ACCESS_RESTRICTED: MOSPI publications list API returned HTTP 403 Forbidden ({list_url}).",
                            )
                        self.diagnostics.failure_reason = "BROWSER_REQUIRED"
                        return DiscoveryResult(
                            success=False,
                            status="BROWSER_REQUIRED",
                            diagnostics=self.diagnostics,
                            remarks="BROWSER_REQUIRED: MOSPI publications list API unreachable; client-side browser execution required.",
                        )
                    break

                items = resp.get("data", [])
                pagination = resp.get("pagination", {})
                total_pages = pagination.get("totalPages", 1) if isinstance(pagination, dict) else 1

                if not items:
                    break

                for it in items:
                    cand = self._parse_publication_item(it, section_name=pub_section)
                    if cand:
                        candidates.append(cand)

                if page >= total_pages:
                    break
                page += 1
            if candidates:
                break

        self.diagnostics.candidates_found = len(candidates)

        if not candidates:
            self.diagnostics.failure_reason = "EMPTY_RESULTS"
            return DiscoveryResult(
                success=False,
                status="EMPTY_RESULTS",
                diagnostics=self.diagnostics,
                remarks="EMPTY_RESULTS: MOSPI publication listing returned 0 items.",
            )

        # Step 3: Strict Target Matching (Never select different publication simply because title is similar!)
        matched_candidates = [
            c for c in candidates
            if self.is_strict_target_match(c["title"], pub_target, pub_keywords, pub_exclude)
        ]

        # If no direct listing title matched, traverse bounded detail pages for family-related entries
        if not matched_candidates and pub_target:
            target_norm_toks = [
                w for w in re.split(r"[\s\-_/:]+", self._normalize_matching_text(pub_target))
                if len(w) >= 3 and not re.match(r"^(?:\d{4}|\d{2}|volume)$", w)
            ]
            detail_cands = [
                c for c in candidates
                if c.get("acquisition_state") == "DETAIL_PAGE_RESOLVED"
                and c.get("detail_page_url")
                and (not target_norm_toks or any(t in self._normalize_matching_text(c["title"]) for t in target_norm_toks))
            ]
            for dc in detail_cands[:5]:
                self._resolve_detail_page_candidate(dc, expected_target=pub_target)
                combined_title = f"{dc.get('title', '')} {dc.get('match_reason', '')}".strip()
                if self.is_strict_target_match(combined_title, pub_target, pub_keywords, pub_exclude):
                    matched_candidates.append(dc)

        if not matched_candidates and pub_target:
            self.diagnostics.failure_reason = "TARGET_NOT_FOUND"
            return DiscoveryResult(
                success=False,
                status="TARGET_NOT_FOUND",
                candidates=candidates,
                diagnostics=self.diagnostics,
                remarks=f"TARGET_NOT_FOUND: Configured publication target '{pub_target}' was not matched among {len(candidates)} discovered candidates.",
            )

        for mc in matched_candidates:
            if mc.get("acquisition_state") == "DETAIL_PAGE_RESOLVED" and mc.get("detail_page_url"):
                self._resolve_detail_page_candidate(mc, expected_target=pub_target)

        matched_candidates.sort(
            key=lambda c: (int(c.get("year") or 0), 1 if c.get("acquisition_state") == "DOCUMENT_URL_RESOLVED" else 0),
            reverse=True,
        )

        if not matched_candidates:
            self.diagnostics.failure_reason = "EMPTY_RESULTS"
            return DiscoveryResult(
                success=False,
                status="EMPTY_RESULTS",
                candidates=candidates,
                diagnostics=self.diagnostics,
                remarks="EMPTY_RESULTS: No relevant candidate matched the configured publication target.",
            )

        # Narrow down multiple matching product items using table_name context (e.g. GSVA/NSVA vs old 1993-2005 NSDP/GSDP)
        if len(matched_candidates) > 1:
            tbl_name_l = (getattr(self.hbs_table, "table_name", None) or "").lower()
            if any(k in tbl_name_l for k in ("value added", "gsva", "nsva")):
                gsva_cands = [
                    c for c in matched_candidates
                    if any(k in ((c.get("title") or "") + " " + (c.get("category") or "")).lower() for k in ("gsva", "nsva", "value added"))
                ]
                if gsva_cands:
                    matched_candidates = gsva_cands
            else:
                # Prefer current non-archived XLSX series over legacy 1993-2005 series if available
                current_cands = [
                    c for c in matched_candidates
                    if not any(old_yr in ((c.get("title") or "") + " " + (c.get("category") or "")).lower() for old_yr in ("1993-94", "1999-2000", "2004-05"))
                ]
                if current_cands:
                    matched_candidates = current_cands

        selected = self._select_best_candidate(matched_candidates)
        self.diagnostics.selected_candidate = selected
        self.diagnostics.resolved_document_url = selected.get("document_url")

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=matched_candidates,
            selected_candidate=selected,
            document_url=selected.get("document_url"),
            diagnostics=self.diagnostics,
            remarks=f"Discovered document via MOSPI publications API: {selected.get('title')}",
        )

    def _fetch_categories(self) -> Optional[List[Dict[str, Any]]]:
        """Fetch category and subcategory hierarchy from MOSPI API."""
        if self._categories_cache is not None:
            return self._categories_cache

        cat_url = f"{self.api_base_url}/category-subcategory/fetch-category-subcategory/by-module"
        payload = {"module_name": "publication_reports"}

        resp = self._post_json(cat_url, payload)
        if not resp or not resp.get("success"):
            return None

        data = resp.get("data", [])
        if data and isinstance(data, list) and isinstance(data[0], dict):
            categories = data[0].get("categories", [])
            self._categories_cache = categories
            return categories

        return []

    def _match_category(
        self, categories: List[Dict[str, Any]], target_section: str
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Match publication section string against categories and subcategories."""
        sec_norm = self.clean_text(target_section).lower()

        # Check exact category match
        for cat in categories:
            cat_name = self.clean_text(cat.get("category") or cat.get("name") or "").lower()
            if cat_name == sec_norm or sec_norm in cat_name or cat_name in sec_norm:
                # Check if section also names a subcategory
                subcats = cat.get("subcategories", [])
                for sc in subcats:
                    sc_name = self.clean_text(sc.get("name") or "").lower()
                    if sc_name and sc_name in sec_norm:
                        return cat, sc
                return cat, None

        # Check subcategories across all categories
        for cat in categories:
            subcats = cat.get("subcategories", [])
            for sc in subcats:
                sc_name = self.clean_text(sc.get("name") or "").lower()
                if sc_name == sec_norm or sec_norm in sc_name:
                    return cat, sc

        return None, None

    def _parse_publication_item(
        self, item: Dict[str, Any], section_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Parse a publication row from MOSPI get-web-publications-report-list."""
        raw_title = item.get("title") or ""
        clean_title = self.clean_text(raw_title)
        if not clean_title:
            return None

        # Extract document URL from file_one, file_two, file_three, file_url
        file_path = ""
        file_obj = None
        for key in ("file_one", "file_two", "file_three"):
            f = item.get(key)
            if isinstance(f, dict) and f.get("path"):
                file_path = f["path"]
                file_obj = f
                break

        if not file_path and item.get("file_url"):
            file_path = str(item["file_url"])

        detail_page_url: Optional[str] = None
        internal_page: Optional[str] = None
        acquisition_state = "DOCUMENT_URL_RESOLVED"
        item_id = item.get("id")
        if not file_path:
            if item_id:
                internal_page = f"{self.base_url}/publications-reports/innerpage/{item_id}"
            if item.get("redirectional_path"):
                r_path = str(item["redirectional_path"]).strip()
                if any(r_path.lower().endswith(ext) for ext in (".pdf", ".xlsx", ".xls", ".csv")):
                    file_path = r_path
                elif r_path:
                    file_path = r_path
                    detail_page_url = self.resolve_url(self.base_url, r_path)
                    acquisition_state = "DETAIL_PAGE_RESOLVED"
            elif internal_page:
                file_path = f"/publications-reports/innerpage/{item_id}"
                detail_page_url = internal_page
                acquisition_state = "DETAIL_PAGE_RESOLVED"

        if not file_path:
            return None

        doc_url = self.resolve_url(self.base_url, file_path)

        # Parse date and period
        pub_year_str = str(item.get("published_year") or "")
        pub_date: Optional[datetime] = None
        if pub_year_str and re.match(r"^\d{4}-\d{2}-\d{2}", pub_year_str):
            try:
                pub_date = datetime.strptime(pub_year_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except Exception:
                pub_date = None

        period_str, s_yr, e_yr = parse_period_and_years(clean_title, doc_url)
        if not e_yr and pub_date:
            e_yr = pub_date.year

        return {
            "title": clean_title,
            "url": doc_url,
            "document_url": doc_url,
            "date": pub_date,
            "date_str": pub_year_str if pub_year_str else None,
            "period": period_str,
            "start_year": s_yr,
            "end_year": e_yr,
            "year": e_yr or s_yr,
            "section": section_name,
            "category": section_name,
            "file_metadata": file_obj or {},
            "raw_item": item,
            "detail_page_url": internal_page or detail_page_url,
            "internal_page": internal_page,
            "redirectional_url": detail_page_url,
            "acquisition_state": acquisition_state,
            "discovery_method": "MOSPI_REST_API",
        }

    def _resolve_detail_page_candidate(self, cand: Dict[str, Any], expected_target: Optional[str] = None) -> None:
        """Resolve an official document URL from a MOSPI publication's internal detail page / chapter API."""
        raw_item = cand.get("raw_item") or {}
        item_id = raw_item.get("id")
        inner_url = cand.get("internal_page") or cand.get("detail_page_url")
        redir_url = cand.get("redirectional_url")

        # 1. Try MOSPI chapter endpoint (serves innerpage/<id> content dynamically)
        if item_id:
            try:
                ch_resp = self._post_json(
                    f"{self.api_base_url}/publications-reports/get-web-chapter-data",
                    {"publication_id": str(item_id)},
                )
                chapters = (ch_resp or {}).get("data") or []
                valid_chapters: List[Tuple[int, str, str]] = []
                for ch in chapters:
                    if not isinstance(ch, dict):
                        continue
                    if not (ch.get("chapter_title") or ch.get("chapter_name")) and ch.get("title"):
                        continue
                    ch_title = self.clean_text(ch.get("chapter_title") or ch.get("chapter_name") or "")
                    f1 = ch.get("file_one") or {}
                    ch_path = f1.get("path") if isinstance(f1, dict) else None
                    if not ch_path:
                        continue
                    ch_url = self.resolve_url(self.base_url, str(ch_path))
                    # Reject auxiliary/companion files even inside chapter listings
                    ch_l = f"{ch_title} {ch_url}".lower()
                    if any(bad in ch_l for bad in ("glossary", "frequently asked question", "faq", "explainer", "environment accounts")):
                        continue
                    score = 10
                    if expected_target and self.is_strict_target_match(ch_title, expected_target):
                        score += 150
                    if "overview" in ch_l:
                        score += 100
                    elif "complete" in ch_l:
                        score += 80
                    elif ch_url.lower().endswith(".pdf"):
                        score += 20
                    valid_chapters.append((score, ch_title, ch_url))

                if valid_chapters:
                    valid_chapters.sort(key=lambda x: x[0], reverse=True)
                    _, best_title, best_url = valid_chapters[0]
                    cand["document_url"] = best_url
                    cand["url"] = best_url
                    cand["detail_page_url"] = inner_url or redir_url
                    cand["acquisition_state"] = "DOCUMENT_URL_RESOLVED"
                    cand["match_reason"] = f"Resolved via internal publication page ({inner_url or item_id}): {best_title}"
                    return
            except Exception as ch_exc:
                self.logger.debug("Chapter API resolution note for %s: %s", item_id, ch_exc)

        # 2. Fall back to shared DetailPageResolutionService (HTML, iframe, embedded JSON, redirects)
        from services.detail_page_resolver import DetailPageResolutionService

        urls_to_try = [u for u in (inner_url, redir_url) if u]
        if not urls_to_try:
            return
        resolver = DetailPageResolutionService(http_client=self.http_client, timeout_seconds=15)
        res = resolver.resolve(urls_to_try, expected_title=cand.get("title"))
        if res.resolved and res.document_url:
            cand["document_url"] = res.document_url
            cand["url"] = res.document_url
            cand["detail_page_url"] = res.detail_page_url or inner_url or redir_url
            cand["acquisition_state"] = "DOCUMENT_URL_RESOLVED"

    def _select_best_candidate(self, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Select the newest candidate using period/year and publication date ranking."""
        tbl_name = getattr(self.hbs_table, "table_name", None)
        pub_name = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name
        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_variant = getattr(self.hbs_table, "publication_variant", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        org_name = getattr(self.source, "organization", None)

        selected = rank_and_select_latest_candidate(
            candidates,
            table_name=tbl_name,
            publication_name=pub_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_variant=pub_variant,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=org_name,
            endpoint_url=self.target_url,
            source_url=self.source.source_url,
        )
        return selected or candidates[0]

    def _post_json(self, url: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Perform POST request and parse JSON, recording structured diagnostics."""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            req_bytes = json.dumps(payload).encode("utf-8")
            resp = self.http_client.post(url, data=req_bytes, headers=headers)
            status_code = resp.status_code if resp else None
            self.diagnostics.record_request(url, method="POST", status_code=status_code, payload=payload)

            if resp and resp.status_code == 200:
                try:
                    return resp.json()
                except Exception as json_err:
                    self.logger.warning("Failed to decode JSON from %s: %s", url, json_err)
                    return None
            else:
                self.logger.warning("POST %s returned HTTP %s", url, status_code)
                return None
        except AccessDeniedError as ad_exc:
            self.diagnostics.record_request(url, method="POST", status_code=403, payload=payload, error=str(ad_exc))
            self.diagnostics.failure_reason = "ACCESS_RESTRICTED"
            self.logger.warning("POST %s returned HTTP 403 Forbidden: %s", url, ad_exc)
            return None
        except Exception as exc:
            self.diagnostics.record_request(url, method="POST", status_code=None, payload=payload, error=str(exc))
            self.logger.warning("POST %s failed: %s", url, exc)
            return None


__all__ = ["MOSPIDiscoveryAdapter"]
