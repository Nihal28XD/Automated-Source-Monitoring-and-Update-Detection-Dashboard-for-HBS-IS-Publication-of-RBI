"""Census of India publication discovery adapter for NADA catalog API and dynamic data portals."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.dashboard_scraper import validate_artifact_bytes
from scrapers.discovery import (
    filter_and_validate_candidates,
    parse_period_and_years,
    rank_and_select_latest_candidate,
)
from scrapers.http_client import ProductionHTTPClient
from services.metadata_service import MetadataService
from utils.exceptions import AccessDeniedError
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)

CENSUS_BASE_URL = "https://censusindia.gov.in"
CENSUS_NADA_API_BASE = "https://censusindia.gov.in/nada/index.php/api/catalog/search/"


class CensusDiscoveryAdapter(BaseDiscoveryAdapter):
    """Adapter for discovering publications and direct documents from Census of India NADA APIs."""

    def __init__(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        target_url: Optional[str] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        api_base_url: str = CENSUS_NADA_API_BASE,
        base_url: str = CENSUS_BASE_URL,
        **kwargs: Any,
    ) -> None:
        super().__init__(source, hbs_table=hbs_table, target_url=target_url, http_client=http_client, **kwargs)
        self.api_base_url = api_base_url.rstrip("/")
        self.base_url = base_url.rstrip("/")
        self._metadata_service = MetadataService()

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Return True if URL or Source belongs to Census of India."""
        url = ""
        name = ""
        org = ""

        if isinstance(url_or_source, str):
            url = url_or_source
        elif isinstance(url_or_source, Source):
            url = getattr(url_or_source, "source_url", "") or ""
            name = getattr(url_or_source, "source_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""
        elif hasattr(url_or_source, "monitoring_endpoint_url"):
            url = getattr(url_or_source, "monitoring_endpoint_url", "") or ""
            name = getattr(url_or_source, "table_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""

        url_lower = url.lower()
        if "censusindia.gov.in" in url_lower:
            return True

        text = f"{name} {org}".lower()
        if "census" in text or "registrar general" in text:
            return True

        return False

    def _extract_slug(self, target_url: str) -> Optional[str]:
        """Extract publication collection slug from target URL (e.g. 'SRSB')."""
        if not target_url:
            return None

        # 1. From path like /census.website/data/SRSB or /data/SRSB
        match = re.search(r"/data/([a-zA-Z0-9_\-]+)", target_url)
        if match:
            return match.group(1).strip()

        # 2. From query param sk=...
        parsed = urlparse(target_url)
        qs = parse_qs(parsed.query)
        if "sk" in qs and qs["sk"]:
            return qs["sk"][0].strip()

        return None

    def discover(self) -> DiscoveryResult:
        """Execute structured discovery workflow for Census of India."""
        target_endpoint = self.target_url or getattr(self.hbs_table, "monitoring_endpoint_url", None) or self.source.source_url
        slug = self._extract_slug(target_endpoint)
        pub_target = getattr(self.hbs_table, "publication_target", "") or getattr(self.hbs_table, "publication_name", "") or getattr(self.source, "publication_name", "") or ""
        target_lower = pub_target.lower()

        # Build prioritized search keys for Census NADA catalog API
        search_keys: List[str] = []

        # If slug is "SRS" and target is/contains "bulletin", official NADA catalog slug is "SRSB"
        if ("srs" in target_lower and "bulletin" in target_lower) or (slug and slug.upper() == "SRS" and "bulletin" in target_lower):
            search_keys.extend(["SRSB", "SRS-BULLETIN", "SRS Bulletin"])
        elif "abridged" in target_lower or "life table" in target_lower:
            search_keys.extend(["SRSALT", "Abridged Life Tables"])
        elif "maternal" in target_lower:
            search_keys.extend(["SRSMMB", "Maternal Mortality"])
        elif "death" in target_lower or "cause of death" in target_lower:
            search_keys.extend(["SRSCOD", "Cause of Death"])
        elif "compendium" in target_lower:
            search_keys.extend(["SRSCOMP", "Compendium"])
        elif "statistical" in target_lower and "srs" in target_lower:
            search_keys.extend(["SRSSTAT", "Statistical Report"])

        if slug and slug not in search_keys:
            search_keys.append(slug)

        if pub_target and pub_target not in search_keys:
            clean_tgt = re.sub(r"[()\[\]\-–—/\\,.:;!?\"']+", " ", pub_target).strip()
            if clean_tgt and clean_tgt not in search_keys:
                search_keys.append(clean_tgt)

        if not search_keys:
            self.diagnostics.failure_reason = "BROWSER_REQUIRED"
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks="BROWSER_REQUIRED: Unable to resolve Census NADA catalog slug from target URL; falling back to browser.",
            )

        # Query NADA API across candidate search keys to collect catalog rows
        all_rows: List[Dict[str, Any]] = []
        seen_catalog_ids: Set[str] = set()

        for sk_query in search_keys:
            api_url = f"{self.api_base_url}/?ps=25&page=1&sk={sk_query}&sort_by=title&sort_order=desc&include_resources=true"
            self.diagnostics.record_request(url=api_url)

            try:
                resp = self.http_client.get(api_url)
                self.diagnostics.pages_examined += 1

                if resp.status_code == 200 and resp.content:
                    data = resp.json()
                    rows: List[Dict[str, Any]] = []
                    if isinstance(data, dict):
                        res_val = data.get("result")
                        if isinstance(res_val, dict) and isinstance(res_val.get("rows"), list):
                            rows = res_val["rows"]
                        elif isinstance(data.get("rows"), list):
                            rows = data["rows"]
                        elif isinstance(data.get("data"), list):
                            rows = data["data"]

                    for r in rows:
                        cid = str(r.get("id") or r.get("title") or "")
                        if cid and cid not in seen_catalog_ids:
                            seen_catalog_ids.add(cid)
                            all_rows.append(r)
            except AccessDeniedError as ad_err:
                self.diagnostics.requests_attempted[-1]["status_code"] = 403
                self.diagnostics.requests_attempted[-1]["error"] = str(ad_err)
                self.diagnostics.failure_reason = "ACCESS_RESTRICTED"
                self.logger.warning("Census NADA API returned HTTP 403 for %s; halting further API search queries.", api_url)
                return DiscoveryResult(
                    success=False,
                    status="ACCESS_DENIED",
                    diagnostics=self.diagnostics,
                    remarks=f"ACCESS_RESTRICTED: Census NADA API returned HTTP 403 Forbidden for {api_url}.",
                    discovery_method="API",
                )
            except Exception as req_err:
                self.diagnostics.requests_attempted[-1]["error"] = str(req_err)
                self.logger.warning("Census NADA API request failed for sk=%s: %s", sk_query, req_err)

        if not all_rows:
            self.diagnostics.failure_reason = "EMPTY_RESULTS"
            return DiscoveryResult(
                success=False,
                status="TARGET_PUBLICATION_NOT_FOUND",
                diagnostics=self.diagnostics,
                remarks=f"TARGET_PUBLICATION_NOT_FOUND: Census NADA API returned 0 catalog records for search keys {search_keys}.",
            )

        # Extract publication candidates from all collected rows
        raw_candidates: List[Dict[str, Any]] = []
        for row in all_rows:
            if not isinstance(row, dict):
                continue
            title = row.get("title")
            if not title:
                continue

            created = row.get("created") or row.get("changed")
            resources = row.get("resources", [])
            doc_url = None

            if isinstance(resources, list):
                # Search for downloadable document resource (prefer PDF, then Excel)
                for res in resources:
                    if isinstance(res, dict) and res.get("link"):
                        link = str(res["link"])
                        if any(ext in link.lower() for ext in [".pdf", ".xlsx", ".xls", ".csv"]):
                            doc_url = link
                            break
                if not doc_url and resources and isinstance(resources[0], dict):
                    doc_url = resources[0].get("link")

            if doc_url:
                parsed_dt = None
                if created:
                    try:
                        import dateutil.parser
                        parsed_dt = dateutil.parser.parse(str(created))
                    except Exception:
                        pass

                raw_candidates.append({
                    "title": str(title).strip(),
                    "url": doc_url,
                    "document_url": doc_url,
                    "date": parsed_dt,
                    "catalog_id": row.get("id"),
                    "resources": resources,
                })

        self.diagnostics.candidates_found = len(raw_candidates)
        self.diagnostics.candidate_titles = [c["title"] for c in raw_candidates]

        # Filter candidates against table configuration
        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        pub_variant = getattr(self.hbs_table, "publication_variant", None)

        accepted_cands, rejected_cands = filter_and_validate_candidates(
            candidates=raw_candidates,
            table_name=getattr(self.hbs_table, "table_name", None),
            publication_name=getattr(self.hbs_table, "publication_name", None) or self.source.publication_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=getattr(self.hbs_table, "organization", None) or self.source.organization,
            endpoint_url=target_endpoint,
            source_url=self.source.source_url,
        )

        self.diagnostics.accepted_candidates = [c.get("title", "") for c in accepted_cands]
        self.diagnostics.rejected_candidates = [
            f"{c.get('title', '')} ({c.get('rejection_reason', 'rejected')})"
            for c in rejected_cands
        ]

        if not accepted_cands:
            self.diagnostics.failure_reason = "NO_MATCHING_CANDIDATE"
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks="BROWSER_REQUIRED: No Census NADA candidate matched target criteria; falling back to browser.",
            )

        chosen = rank_and_select_latest_candidate(
            candidates=accepted_cands,
            table_name=getattr(self.hbs_table, "table_name", None),
            publication_name=getattr(self.hbs_table, "publication_name", None) or self.source.publication_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            publication_variant=pub_variant,
            organization=getattr(self.hbs_table, "organization", None) or self.source.organization,
            endpoint_url=target_endpoint,
            source_url=self.source.source_url,
        )

        if not chosen:
            self.diagnostics.failure_reason = "SELECTION_FAILED"
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks="BROWSER_REQUIRED: Failed to rank/select Census candidate; falling back to browser.",
            )

        resolved_doc_url = chosen.get("url") or chosen.get("document_url")
        self.diagnostics.selected_candidate = chosen
        self.diagnostics.resolved_document_url = resolved_doc_url

        # Download and validate publication document
        try:
            self.diagnostics.record_request(url=resolved_doc_url)
            doc_resp = self.http_client.get(resolved_doc_url)
            if doc_resp.status_code != 200 or not doc_resp.content:
                return DiscoveryResult(
                    success=False,
                    status="BROWSER_REQUIRED",
                    diagnostics=self.diagnostics,
                    remarks=f"BROWSER_REQUIRED: Failed to download document from {resolved_doc_url} (HTTP {doc_resp.status_code}); falling back to browser.",
                )

            downloaded_bytes = doc_resp.content
            fn = os.path.basename(urlparse(resolved_doc_url).path)
            is_valid, art_t, val_err = validate_artifact_bytes(
                downloaded_bytes,
                filename=fn,
                allow_json=False,
            )

            if not is_valid:
                return DiscoveryResult(
                    success=False,
                    status="BROWSER_REQUIRED",
                    diagnostics=self.diagnostics,
                    remarks=f"BROWSER_REQUIRED: Downloaded artifact failed validation: {val_err}; falling back to browser.",
                )

            chosen["file_hash"] = calculate_sha256(downloaded_bytes)
            chosen["file_size"] = len(downloaded_bytes)
            chosen["artifact_type"] = art_t
            chosen["filename"] = fn

            # Extract publication date
            raw_date = chosen.get("date")
            if raw_date:
                try:
                    import dateutil.parser
                    chosen["publication_date"] = dateutil.parser.parse(str(raw_date))
                except Exception:
                    pass

            chosen["discovery_method"] = "API"

            return DiscoveryResult(
                success=True,
                status="SUCCESS",
                candidates=accepted_cands,
                selected_candidate=chosen,
                document_url=resolved_doc_url,
                raw_content=downloaded_bytes,
                diagnostics=self.diagnostics,
                remarks="Census discovery succeeded via official NADA catalog API.",
                discovery_method="API",
            )

        except AccessDeniedError as dl_403:
            if self.diagnostics.requests_attempted:
                self.diagnostics.requests_attempted[-1]["status_code"] = 403
                self.diagnostics.requests_attempted[-1]["error"] = str(dl_403)
            self.diagnostics.failure_reason = "ACCESS_RESTRICTED"
            self.logger.warning("Census document download returned HTTP 403 for %s: %s", resolved_doc_url, dl_403)
            return DiscoveryResult(
                success=False,
                status="ACCESS_DENIED",
                diagnostics=self.diagnostics,
                remarks=f"ACCESS_RESTRICTED: Document download returned HTTP 403 Forbidden ({resolved_doc_url}).",
                discovery_method="API",
            )
        except Exception as dl_err:
            self.logger.warning("Census document download failed: %s", dl_err)
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks=f"BROWSER_REQUIRED: Document download failed ({dl_err}); falling back to browser.",
            )
