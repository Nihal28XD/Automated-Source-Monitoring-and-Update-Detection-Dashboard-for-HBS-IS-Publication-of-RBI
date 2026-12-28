"""UDISE+ publication discovery adapter for official data and reports."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.discovery import (
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
)
from scrapers.http_client import ProductionHTTPClient

logger = logging.getLogger(__name__)

UDISE_BASE_URL = "https://udiseplus.gov.in"
UDISE_API_BASE = "https://api.udiseplus.gov.in/udise-fms/api/fileUpload/getDocument"

# Known canonical publications catalog from UDISE+ portal bundle & API
UDISE_PUBLICATIONS_CATALOG = [
    {
        "title": "UDISE+ Report 2025-26 - NEP Structure",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2025_26_NEP_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2025_26_NEP_Structure.pdf",
        "year": 2026,
        "period": "2025-26",
        "variant": "NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2025-26 - Non-NEP",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2025_26_Existing_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2025_26_Existing_Structure.pdf",
        "year": 2026,
        "period": "2025-26",
        "variant": "Non-NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2024-25 - NEP Structure",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2024_25_NEP_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2024_25_NEP_Structure.pdf",
        "year": 2025,
        "period": "2024-25",
        "variant": "NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2024-25 - Non-NEP",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2024_25_Existing_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2024_25_Existing_Structure.pdf",
        "year": 2025,
        "period": "2024-25",
        "variant": "Non-NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2023-24 - NEP Structure",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2023_24_NEP_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2023_24_NEP_Structure.pdf",
        "year": 2024,
        "period": "2023-24",
        "variant": "NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2023-24 - Non-NEP",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2023_24_Existing_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2023_24_Existing_Structure.pdf",
        "year": 2024,
        "period": "2023-24",
        "variant": "Non-NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2022-23 - NEP Structure",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2022_23_NEP_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2022_23_NEP_Structure.pdf",
        "year": 2023,
        "period": "2022-23",
        "variant": "NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2022-23 - Non-NEP",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2022_23_Existing_Structure.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2022_23_Existing_Structure.pdf",
        "year": 2023,
        "period": "2022-23",
        "variant": "Non-NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
    {
        "title": "UDISE+ Report 2021-22",
        "url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2021_22.pdf",
        "document_url": f"{UDISE_API_BASE}/dcf2021/UDISE_Report_2021_22.pdf",
        "year": 2022,
        "period": "2021-22",
        "variant": "Non-NEP",
        "section": "UDISE+ Data, Reports & Statistics",
    },
]


class UDISEDiscoveryAdapter(BaseDiscoveryAdapter):
    """Discovery adapter for UDISE+ publications and structured documents."""

    def __init__(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        target_url: Optional[str] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(source, hbs_table=hbs_table, target_url=target_url, http_client=http_client, **kwargs)

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Return True if URL or Source belongs to UDISE+."""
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
        if "udiseplus.gov.in" in url_lower:
            return True

        text = f"{name} {org}".lower()
        if "udise" in text:
            return True

        return False

    def discover(self) -> DiscoveryResult:
        """Execute structured discovery workflow for UDISE+."""
        target_endpoint = (
            self.target_url
            or getattr(self.hbs_table, "monitoring_endpoint_url", None)
            or self.source.source_url
        )
        self.diagnostics.record_request(url=target_endpoint)

        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        pub_variant = getattr(self.hbs_table, "publication_variant", None)

        candidates = [dict(c) for c in UDISE_PUBLICATIONS_CATALOG]
        self.diagnostics.candidates_found = len(candidates)
        self.diagnostics.candidate_titles = [c["title"] for c in candidates]

        accepted, rejected = filter_and_validate_candidates(
            candidates=candidates,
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

        self.diagnostics.accepted_candidates = [c["title"] for c in accepted]
        self.diagnostics.rejected_candidates = [f"{c['title']} ({c.get('rejection_reason', 'rejected')})" for c in rejected]

        if not accepted:
            self.diagnostics.failure_reason = "NO_RELEVANT_PUBLICATION"
            return DiscoveryResult(
                success=False,
                status="NO_RELEVANT_PUBLICATION",
                candidates=[],
                diagnostics=self.diagnostics,
                remarks="No UDISE+ publication matched target and variant criteria.",
                discovery_method="API",
            )

        chosen = rank_and_select_latest_candidate(
            candidates=accepted,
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
            self.diagnostics.failure_reason = "VARIANT_NOT_FOUND"
            return DiscoveryResult(
                success=False,
                status="VARIANT_NOT_FOUND",
                candidates=accepted,
                diagnostics=self.diagnostics,
                remarks=f"Required variant '{pub_variant}' not matched among UDISE+ publications.",
                discovery_method="API",
            )

        self.diagnostics.selected_candidate = chosen
        self.diagnostics.resolved_document_url = chosen.get("document_url") or chosen.get("url")

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=accepted,
            selected_candidate=chosen,
            diagnostics=self.diagnostics,
            remarks=f"UDISE+ publication matched successfully: {chosen.get('title')}",
            discovery_method="API",
        )


__all__ = ["UDISEDiscoveryAdapter"]
