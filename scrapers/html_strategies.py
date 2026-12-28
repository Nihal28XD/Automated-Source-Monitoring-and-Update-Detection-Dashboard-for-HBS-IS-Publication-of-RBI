from __future__ import annotations

from abc import ABC, abstractmethod
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urljoin
from bs4 import BeautifulSoup

from database.models import Source
from scrapers.discovery import extract_edition_and_version, parse_period_and_years

NAV_EXCLUDE_EXACT = {
    "home", "about us", "organisation structure", "departments", "offices",
    "college of agricultural banking", "reserve bank staff college",
    "college of supervisors", "rbi's functions and working", "governors",
    "deputy governors", "executive directors", "communication policy of rbi",
    "annual publications", "half-yearly publications", "quarterly publications",
    "monthly publications", "weekly publications", "occasional publications",
    "sdds", "nsdp", "data releases", "publications available on subscription",
    "general information", "rbi history", "the rbi museum", "rbi monetary museum",
    "notifications", "master directions", "master circulars", "amendment directions",
    "draft notifications/guidelines", "draft directions (re-wise)",
    "index to rbi circulars", "standalone circulars", "circulars withdrawn",
    "press releases", "speeches", "media interactions", "memorial lectures",
    "podcasts", "biennial", "annual", "half-yearly", "quarterly", "bi-monthly",
    "monthly", "weekly", "occasional", "reports", "working papers", "act", "rules",
    "regulations", "schemes", "external research schemes", "rbi occasional papers",
    "rbi bulletin", "history", "drg studies", "klems", "state statistics and finances",
    "database on indian economy", "public debt statistics", "list of returns",
    "data definition", "validation rules/ taxonomy", "list of rbi reporting portals",
    "faqs of rbi reporting portals", "publications", "bank holidays", "banking glossary",
    "citizen's charter", "complaints", "contact us", "covid-19 measures", "e-lms",
    "events", "faqs", "financial education", "forms", "ifsc/micr codes",
    "important websites", "opportunities@rbi", "rbi clarifications", "rbi kehta hai",
    "right to information act", "tenders", "rss", "twitter", "youtube", "instagram",
    "facebook", "linkedin", "sitemap", "disclaimer and website policies",
    "web information manager", "accessibility statement", "screen reader and accessibility help",
    "skip to main content", "not pressed", "pressed", "top", "back to previous page",
    "hindi", "हिंदी"
}

STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
    "by", "from", "up", "about", "into", "over", "after", "is", "are", "was", "were",
    "be", "been", "being", "have", "has", "had", "do", "does", "did", "as"
}


class BaseHTMLExtractionStrategy(ABC):
    """Abstract base strategy for HTML source extraction."""

    @abstractmethod
    def build_target_url(self, source: Source) -> str:
        """Construct or resolve the absolute target URL to fetch for this source."""
        pass

    @abstractmethod
    def extract_candidates(
        self,
        soup: BeautifulSoup,
        base_url: str,
        publication_section: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Extract candidate publication entries from parsed HTML soup."""
        pass


GENERIC_LINK_TEXTS = {
    "download", "view", "pdf", "view pdf", "download pdf", "click here",
    "details", "view details", "read more", "more details", "link", "file",
    "open", "view report", "download file", "full report",
    "report", "document", "view document", "download xls", "download xlsx", "download csv",
}


def is_javascript_shell(soup: BeautifulSoup) -> bool:
    """Detect if HTML represents an unrendered client-side JavaScript application shell."""
    if not soup:
        return False

    # Check for prominent SPA root markers
    for tag_name in ("app-root", "router-outlet", "ng-component"):
        if soup.find(tag_name):
            return True

    for el_id in ("root", "app", "__next", "__nuxt", "application-root"):
        el = soup.find(id=el_id)
        if el and len(el.get_text(strip=True)) < 150:
            return True

    # Check if body text is essentially empty while script bundles are present
    body = soup.find("body")
    if body:
        clean_body = BeautifulSoup(str(body), "html.parser")
        for tag in clean_body(["script", "style", "noscript"]):
            tag.decompose()
        visible_text = clean_body.get_text(separator=" ", strip=True)
        scripts = soup.find_all("script", src=True)
        if len(visible_text) < 150 and len(scripts) >= 1:
            for s in scripts:
                src = str(s.get("src", "")).lower()
                if any(k in src for k in ["main", "runtime", "bundle", "chunk", "app", "polyfills", "vendor"]):
                    return True

    return False


class GenericHTMLStrategy(BaseHTMLExtractionStrategy):
    """Default strategy for standard HTML publication listings with section context preservation."""

    def __init__(self) -> None:
        self.last_section_found: Optional[bool] = None
        self.is_dynamic_shell: bool = False

    def build_target_url(self, source: Source) -> str:
        return source.source_url


    def locate_section_container(
        self,
        soup: BeautifulSoup,
        publication_section: str,
    ) -> Tuple[List[Any], bool]:
        """Locate the container element or sibling element range for the given publication section heading.

        Supports:
        - h1/h2/h3/h4/h5/h6 tags
        - div-based headings, card titles, section titles
        - accordion headers (buttons, panels, accordion-item, collapse containers)
        - table section headers (captions, th, tr.section-header)
        - accessible ARIA headings ([role="heading"], [aria-level])

        Returns:
            Tuple of (containers: List[Any], section_found: bool)
        """
        if not publication_section or not publication_section.strip():
            return [soup], True

        sec_target_norm = re.sub(r"\s+", " ", publication_section).strip().lower()
        sec_tokens = [
            w for w in re.findall(r"[a-zA-Z0-9]+", sec_target_norm)
            if (w not in STOP_WORDS or w.isdigit()) and w not in {"udise", "rbi", "niti", "mospi", "census", "cbhi"}
        ]

        # 1. Gather all potential heading elements
        heading_candidates = []
        heading_candidates.extend(soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "summary", "legend", "caption"]))
        heading_candidates.extend(soup.find_all(attrs={"role": "heading"}))
        heading_candidates.extend(soup.find_all(
            ["div", "button", "a", "span", "p", "th"],
            class_=re.compile(r"heading|title|header|accordion|panel-heading|section-title|section-header|card-header", re.I),
        ))

        seen_els = set()
        unique_headings = []
        for el in heading_candidates:
            if id(el) not in seen_els:
                seen_els.add(id(el))
                unique_headings.append(el)

        matched_el = None
        for el in unique_headings:
            el_text = re.sub(r"\s+", " ", el.get_text(separator=" ", strip=True)).lower()
            if not el_text or len(el_text) < 3 or el_text in NAV_EXCLUDE_EXACT or el_text in GENERIC_LINK_TEXTS:
                continue

            exact_match = (el_text == sec_target_norm)
            phrase_match = (sec_target_norm in el_text) or (el_text in sec_target_norm and len(el_text) >= 6)
            token_match = False
            if sec_tokens:
                # Use word-boundary matching for each token
                matched_cnt = sum(1 for tk in sec_tokens if re.search(rf"\b{re.escape(tk)}\b", el_text))
                if matched_cnt == len(sec_tokens) or (len(sec_tokens) >= 2 and matched_cnt / len(sec_tokens) >= 0.75):
                    token_match = True

            if exact_match or phrase_match or token_match:
                matched_el = el
                break

        if not matched_el:
            return [], False

        # 2. Identify the content container for the matched heading
        current = matched_el.parent
        while current and current.name not in ["body", "html", "[document]"]:
            classes = current.get("class", [])
            class_str = " ".join(classes).lower()

            if current.name in ["section", "article", "fieldset", "table"]:
                return [current], True

            if any(c in classes for c in ["accordion-item", "accordion-collapse", "panel", "card", "tab-pane", "section-box", "box", "content-section"]):
                if not any(h_cls in class_str for h_cls in ["card-header", "panel-heading", "accordion-header", "section-header"]):
                    return [current], True

            current = current.parent

        parent = matched_el.parent
        if parent and parent.name not in ["body", "html", "[document]"]:
            sibling_headings = parent.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
            if len(sibling_headings) <= 1:
                return [parent], True

        level_match = re.match(r"h(\d)", matched_el.name.lower())
        if level_match:
            curr_lvl = int(level_match.group(1))
            stop_tags = [f"h{lvl}" for lvl in range(1, curr_lvl + 1)]
        else:
            stop_tags = ["h1", "h2", "h3"]

        collected_siblings = []
        for sib in matched_el.find_next_siblings():
            if sib.name and sib.name.lower() in stop_tags:
                break
            collected_siblings.append(sib)

        if collected_siblings:
            return collected_siblings, True

        return [matched_el.parent or matched_el], True

    def extract_candidates(
        self,
        soup: BeautifulSoup,
        base_url: str,
        publication_section: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        self.is_dynamic_shell = is_javascript_shell(soup)
        clean_soup = BeautifulSoup(str(soup), "html.parser")
        for tag in clean_soup(["script", "style", "header", "footer", "nav"]):
            tag.decompose()


        if publication_section and publication_section.strip():
            target_scopes, section_found = self.locate_section_container(clean_soup, publication_section)
            self.last_section_found = section_found
            if not section_found or not target_scopes:
                return []
        else:
            target_scopes = [clean_soup]
            self.last_section_found = None

        candidates: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()

        for scope in target_scopes:
            if not hasattr(scope, "name") or not scope.name:
                continue

            # Find all clickable / downloadable elements inside this scope (including the scope element itself)
            found_elements = []
            if scope.name in ["a", "area", "button", "input"]:
                found_elements.append(scope)
            elif any(k in getattr(scope, "attrs", {}) for k in [
                "data-url", "data-href", "data-download-url", "data-download",
                "data-file", "data-filepath", "data-link", "ng-href",
                "data-ng-href", "[href]", "ng-attr-href"
            ]):
                found_elements.append(scope)

            found_elements.extend(scope.find_all("a"))
            found_elements.extend(scope.find_all("area"))
            found_elements.extend(scope.find_all("button"))
            found_elements.extend(scope.find_all("input"))
            found_elements.extend(scope.find_all(
                lambda tag: tag.name not in ["a", "area", "button", "input"] and any(
                    k in tag.attrs for k in [
                        "data-url", "data-href", "data-download-url", "data-download",
                        "data-file", "data-filepath", "data-link", "ng-href",
                        "data-ng-href", "[href]", "ng-attr-href"
                    ]
                )
            ))

            seen_scope_els = set()
            unique_elements = []
            for el in found_elements:
                if id(el) not in seen_scope_els:
                    seen_scope_els.add(id(el))
                    unique_elements.append(el)

            for a in unique_elements:
                raw_href = (
                    a.get("href")
                    or a.get("ng-href")
                    or a.get("data-ng-href")
                    or a.get("[href]")
                    or a.get("ng-attr-href")
                    or a.get("data-url")
                    or a.get("data-href")
                    or a.get("data-download-url")
                    or a.get("data-download")
                    or a.get("data-file")
                    or a.get("data-filepath")
                    or a.get("data-link")
                    or a.get("data-src")
                    or ""
                )

                if not raw_href and a.get("onclick"):
                    onclick_val = str(a.get("onclick"))
                    m_click = re.search(r"(?:window\.open|location\.href\s*=)\s*\(\s*['\"]([^'\"]+)['\"]", onclick_val)
                    if m_click:
                        raw_href = m_click.group(1)

                if not isinstance(raw_href, str):
                    continue

                raw_href = raw_href.strip()
                if not raw_href or raw_href.startswith("javascript") or raw_href.startswith("#") or raw_href.startswith("mailto:"):
                    continue

                full_url = urljoin(str(base_url or ""), raw_href)
                if full_url in seen_urls:
                    continue

                raw_text = re.sub(r"\s+", " ", a.get_text(separator=" ", strip=True))
                text_clean = raw_text.lower().strip()

                if text_clean in NAV_EXCLUDE_EXACT:
                    continue

                anchor_attrs = {
                    k: v for k, v in a.attrs.items()
                    if isinstance(v, (str, int, float, bool, list))
                }

                # Check if raw_text is generic (including "Download File (English)" / "Download File (Hindi)")
                text_no_lang_size = re.sub(
                    r"\s*\(\s*(?:english|hindi|en|hi|pdf|excel|xlsx|xls|csv|zip|\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes))\s*\)\s*",
                    " ",
                    text_clean,
                ).strip()
                lang_match = re.search(r"\b(english|hindi)\b", text_clean, re.IGNORECASE)
                is_size = bool(re.match(r"^\(?\s*\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes)\s*\)?$", text_clean))
                is_generic_text = (
                    not raw_text
                    or text_clean in GENERIC_LINK_TEXTS
                    or text_no_lang_size in GENERIC_LINK_TEXTS
                    or is_size
                    or text_clean in {"click here", "read more", "view", "download", "link", "details", "pdf", "file", "open", "here", "view file", "download document"}
                )

                candidate_title = raw_text
                extracted_variant = None

                # Check parent container / row heading context and column header
                parent_header_text = None
                col_header_text = None
                parent_row = a.find_parent("tr")
                if parent_row:
                    cells = parent_row.find_all(["td", "th"])
                    cell_containing_a = a.find_parent(["td", "th"])
                    if cell_containing_a and cell_containing_a in cells:
                        cell_idx = cells.index(cell_containing_a)
                        table_el = parent_row.find_parent("table")
                        if table_el:
                            thead = table_el.find("thead")
                            th_cells = []
                            if thead:
                                th_row = thead.find("tr")
                                if th_row:
                                    th_cells = th_row.find_all(["th", "td"])
                            if not th_cells:
                                first_tr = table_el.find("tr")
                                if first_tr and first_tr != parent_row:
                                    th_cells = first_tr.find_all(["th", "td"])
                            if th_cells and cell_idx < len(th_cells):
                                th_text = re.sub(r"\s+", " ", th_cells[cell_idx].get_text(separator=" ", strip=True))
                                if th_text and len(th_text) >= 2 and th_text.lower() not in NAV_EXCLUDE_EXACT and th_text.lower() not in GENERIC_LINK_TEXTS:
                                    col_header_text = th_text

                    for cell in cells:
                        cell_text = re.sub(r"\s+", " ", cell.get_text(separator=" ", strip=True))
                        cell_lower = cell_text.lower()
                        cell_is_size = bool(re.match(r"^\(?\s*\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes)\s*\)?$", cell_lower))
                        if cell_text and len(cell_text) >= 3 and cell_lower not in NAV_EXCLUDE_EXACT and cell_lower not in GENERIC_LINK_TEXTS and not cell_is_size:
                            parent_header_text = cell_text
                            break

                if not parent_header_text:
                    curr_p = a.parent
                    while curr_p and curr_p.name not in ["body", "html", "[document]"]:
                        header_el = curr_p.find(["h1", "h2", "h3", "h4", "h5", "h6", "summary", "strong", "b", "legend"])
                        if header_el:
                            h_text = re.sub(r"\s+", " ", header_el.get_text(separator=" ", strip=True))
                            h_is_size = bool(re.match(r"^\(?\s*\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes)\s*\)?$", h_text.lower()))
                            if len(h_text) >= 3 and h_text.lower() not in NAV_EXCLUDE_EXACT and h_text.lower() not in GENERIC_LINK_TEXTS and not h_is_size:
                                parent_header_text = h_text
                                break
                        curr_p = curr_p.parent

                if not parent_header_text:
                    prev_heading = a.find_previous(["h1", "h2", "h3", "h4", "h5", "h6"])
                    if prev_heading:
                        h_text = re.sub(r"\s+", " ", prev_heading.get_text(separator=" ", strip=True))
                        h_is_size = bool(re.match(r"^\(?\s*\d+(?:\.\d+)?\s*(?:kb|mb|gb|bytes)\s*\)?$", h_text.lower()))
                        if len(h_text) >= 3 and h_text.lower() not in NAV_EXCLUDE_EXACT and h_text.lower() not in GENERIC_LINK_TEXTS and not h_is_size:
                            parent_header_text = h_text

                attr_title = (
                    a.get("title")
                    or a.get("aria-label")
                    or a.get("data-title")
                    or a.get("data-variant")
                    or a.get("data-name")
                    or a.get("alt")
                    or ""
                ).strip()

                if col_header_text:
                    if parent_header_text and col_header_text.lower() not in parent_header_text.lower():
                        if col_header_text.lower() in GENERIC_LINK_TEXTS:
                            candidate_title = parent_header_text
                        else:
                            candidate_title = f"{parent_header_text} - {col_header_text}"
                    else:
                        candidate_title = col_header_text
                    extracted_variant = lang_match.group(1).title() if lang_match else col_header_text
                    if lang_match and lang_match.group(1).lower() == "hindi" and "(hindi)" not in candidate_title.lower():
                        candidate_title = f"{candidate_title} (Hindi)"
                elif attr_title and len(attr_title) >= 2 and attr_title.lower() not in NAV_EXCLUDE_EXACT and attr_title.lower() not in GENERIC_LINK_TEXTS:
                    if parent_header_text and attr_title.lower() not in parent_header_text.lower():
                        candidate_title = f"{parent_header_text} - {attr_title}"
                    else:
                        candidate_title = attr_title
                    extracted_variant = attr_title
                elif is_generic_text:
                    if parent_header_text:
                        if lang_match and lang_match.group(1).lower() == "hindi":
                            candidate_title = f"{parent_header_text} (Hindi)"
                            extracted_variant = "Hindi"
                        elif lang_match:
                            candidate_title = parent_header_text
                            extracted_variant = lang_match.group(1).title()
                        elif raw_text and raw_text.lower() not in GENERIC_LINK_TEXTS and not is_size and raw_text.lower() not in parent_header_text.lower():
                            candidate_title = f"{parent_header_text} - {raw_text}"
                            extracted_variant = raw_text
                        else:
                            candidate_title = parent_header_text
                    elif any(full_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip"]):
                        url_filename = full_url.split("/")[-1].split("?")[0]
                        cleaned_name = re.sub(r"[_\-]+", " ", url_filename.rsplit(".", 1)[0]).strip()
                        if len(cleaned_name) >= 3:
                            candidate_title = cleaned_name
                else:
                    if parent_header_text and len(raw_text) <= 25 and parent_header_text.lower() not in raw_text.lower():
                        cand_has_yr = bool(re.search(r"\b(19|20)\d{2}\b", raw_text))
                        parent_has_yr = bool(re.search(r"\b(19|20)\d{2}\b", parent_header_text))
                        if not cand_has_yr or parent_has_yr or len(raw_text) <= 8:
                            candidate_title = f"{parent_header_text} - {raw_text}"
                            extracted_variant = raw_text

                if not candidate_title or len(candidate_title) < 3 or candidate_title.lower() in NAV_EXCLUDE_EXACT:
                    continue

                seen_urls.add(full_url)

                # Extract section context from outer section/article containers or preceding h1/h2 headings
                section_name = publication_section
                if not section_name:
                    outer_section = a.find_parent(["section", "article", "fieldset"])
                    if outer_section:
                        sec_header = outer_section.find(["h1", "h2", "h3", "summary", "legend"])
                        if sec_header:
                            h_text = re.sub(r"\s+", " ", sec_header.get_text(strip=True))
                            if len(h_text) >= 3 and h_text.lower() not in NAV_EXCLUDE_EXACT and h_text.lower() not in GENERIC_LINK_TEXTS:
                                section_name = h_text

                if not section_name:
                    prev_h = a.find_previous(["h1", "h2"])
                    if prev_h:
                        h_text = re.sub(r"\s+", " ", prev_h.get_text(strip=True))
                        if len(h_text) >= 3 and h_text.lower() not in NAV_EXCLUDE_EXACT and h_text.lower() not in GENERIC_LINK_TEXTS:
                            section_name = h_text

                if not section_name:
                    parent_container = a.find_parent(["div"])
                    if parent_container:
                        header_el = parent_container.find(["h1", "h2", "h3", "h4", "h5", "h6", "summary", "legend"])
                        if header_el:
                            h_text = re.sub(r"\s+", " ", header_el.get_text(strip=True))
                            if len(h_text) >= 3 and h_text.lower() not in NAV_EXCLUDE_EXACT and h_text.lower() not in GENERIC_LINK_TEXTS:
                                section_name = h_text

                # Extract date string if present in row or card container
                date_str = None
                container_for_date = a.find_parent(["tr", "article", "div", "li"])
                if container_for_date:
                    cont_text = container_for_date.get_text(separator=" ", strip=True)
                    date_match = re.search(
                        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b",
                        cont_text,
                        re.IGNORECASE,
                    ) or re.search(
                        r"\b\d{1,2}[-/](Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|\d{2})[-/]\d{4}\b",
                        cont_text,
                        re.IGNORECASE,
                    )
                    if date_match:
                        date_str = date_match.group(0)

                if not date_str:
                    date_match = re.search(
                        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b",
                        candidate_title,
                        re.IGNORECASE,
                    )
                    if date_match:
                        date_str = date_match.group(0)

                # Multi-year span check and edition/version extraction
                period_str, start_yr, end_yr = parse_period_and_years(candidate_title, full_url)
                year_val = end_yr or start_yr
                if year_val is None:
                    year_match = re.search(r"\b(19|20)\d{2}\b", candidate_title)
                    year_val = int(year_match.group(0)) if year_match else None
                if not period_str and year_val:
                    period_str = str(year_val)
                    start_yr = year_val
                    end_yr = year_val

                edition_str, version_val, volume_str = extract_edition_and_version(candidate_title, full_url)

                is_doc_url = any(
                    full_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"]
                ) or "download" in full_url.lower()

                cand_display = f"{raw_text} {attr_title or ''} {col_header_text or ''}".strip() or candidate_title

                candidates.append(
                    {
                        "title": candidate_title,
                        "display_text": raw_text,
                        "candidate_display_text": cand_display,
                        "candidate_href": raw_href,
                        "exact_href": raw_href,
                        "raw_href": raw_href,
                        "url": full_url,
                        "resolved_url": full_url,
                        "resolved_absolute_url": full_url,
                        "document_url": full_url if is_doc_url else None,
                        "section": section_name,
                        "parent_section": publication_section or section_name,
                        "category": section_name,
                        "variant": extracted_variant,
                        "source_page_url": base_url,
                        "anchor_attributes": anchor_attrs,
                        "date_str": date_str,
                        "year": end_yr or year_val,
                        "period": period_str,
                        "start_year": start_yr,
                        "end_year": end_yr,
                        "edition": edition_str,
                        "volume": volume_str,
                        "version": version_val,
                        "order_index": len(candidates),
                        "discovery_method": "HTML_SECTION_LINK",
                    }
                )

        return candidates



class RBIAnnualPublicationsStrategy(BaseHTMLExtractionStrategy):
    """Source-specific extraction strategy for RBI Annual Publications / Handbook of Statistics."""

    def build_target_url(self, source: Source) -> str:
        target_url = source.source_url
        if "AnnualPublications.aspx" in target_url and "head=" not in target_url:
            param = quote(source.source_name or "Handbook of Statistics on Indian Economy")
            return f"{target_url}?head={param}"
        return target_url

    def extract_candidates(
        self,
        soup: BeautifulSoup,
        base_url: str,
        publication_section: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clean_soup = BeautifulSoup(str(soup), "html.parser")
        for tag in clean_soup(["script", "style", "header", "footer", "nav"]):
            tag.decompose()

        container = clean_soup.find(id="pnlMain") or clean_soup
        candidates: List[Dict[str, Any]] = []
        seen_urls: Set[str] = set()

        for row in container.find_all("tr"):
            cells = row.find_all("td")
            if not cells:
                continue

            a_tags = row.find_all("a", href=True)
            if not a_tags:
                continue

            selected_a = None
            for a in a_tags:
                h = a["href"].strip()
                if not h or h.startswith("javascript") or h.startswith("#") or h.startswith("mailto:"):
                    continue
                if h.lower().endswith(".pdf") or "rbidocs" in h.lower() or "pdfs" in h.lower():
                    selected_a = a
                    break
                if not selected_a and "data.rbi.org.in" not in h.lower():
                    selected_a = a

            if not selected_a:
                for a in a_tags:
                    h = a["href"].strip()
                    if h and not h.startswith("javascript") and not h.startswith("#") and not h.startswith("mailto:"):
                        selected_a = a
                        break

            if not selected_a:
                continue

            href = selected_a["href"].strip()
            full_url = urljoin(base_url, href)
            if full_url in seen_urls:
                continue

            cell_0_clone = BeautifulSoup(str(cells[0]), "html.parser")
            for inline_a in cell_0_clone.find_all("a"):
                inline_a.decompose()

            cell_0_text = re.sub(r"\s+", " ", cell_0_clone.get_text(separator=" ", strip=True))
            cell_0_text = re.sub(r"\s*\(?\s*Note\s*:.*?\)?$", "", cell_0_text, flags=re.IGNORECASE).strip()
            cell_0_text = re.sub(r"\s*Note\s*:.*$", "", cell_0_text, flags=re.IGNORECASE).strip()

            link_text = re.sub(r"\s+", " ", selected_a.get_text(strip=True))

            if cell_0_text and len(cell_0_text) > 4 and not cell_0_text.lower().endswith("kb"):
                title = cell_0_text
            else:
                title = link_text

            if not title or len(title) < 4 or title.lower() in NAV_EXCLUDE_EXACT:
                continue

            seen_urls.add(full_url)
            row_text = row.get_text(separator=" ", strip=True)

            date_match = re.search(
                r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s+\d{4}\b",
                row_text,
                re.IGNORECASE,
            )
            year_match = re.search(r"\b(19|20)\d{2}\b", row_text) or re.search(r"\b(19|20)\d{2}\b", title)
            year_val = int(year_match.group(0)) if year_match else None

            # Multi-year span check
            range_match = re.search(r"\b(19\d{2}|20\d{2})\s*[-–—/]\s*(19\d{2}|20\d{2}|\d{2})\b", row_text)
            period_str = None
            start_yr = None
            end_yr = None
            if range_match:
                s_str, e_str = range_match.group(1), range_match.group(2)
                start_yr = int(s_str)
                end_yr = int(s_str[:2] + e_str) if len(e_str) == 2 else int(e_str)
                period_str = f"{start_yr}-{end_yr}"
            elif year_val:
                period_str = str(year_val)
                start_yr = year_val
                end_yr = year_val

            is_doc_url = any(
                full_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip", ".json"]
            ) or "rbidocs" in full_url.lower()

            candidates.append(
                {
                    "title": title,
                    "exact_href": href,
                    "url": full_url,
                    "document_url": full_url if is_doc_url else None,
                    "section": "Annual Publications",
                    "category": "Annual Publications",
                    "date_str": date_match.group(0) if date_match else None,
                    "year": year_val,
                    "period": period_str,
                    "start_year": start_yr,
                    "end_year": end_yr,
                    "order_index": len(candidates),
                }
            )

        return candidates


def get_html_extraction_strategy(source: Source) -> BaseHTMLExtractionStrategy:
    """Factory resolver for HTML extraction strategies."""
    url = (source.source_url or "").lower()
    name = (source.source_name or "").lower()
    if "annualpublications.aspx" in url or "handbook of statistics" in name:
        return RBIAnnualPublicationsStrategy()
    return GenericHTMLStrategy()


__all__ = [
    "BaseHTMLExtractionStrategy",
    "GenericHTMLStrategy",
    "RBIAnnualPublicationsStrategy",
    "get_html_extraction_strategy",
]
