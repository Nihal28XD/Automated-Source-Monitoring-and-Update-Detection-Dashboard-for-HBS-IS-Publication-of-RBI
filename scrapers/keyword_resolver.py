"""Structured publication keyword & dimension resolution and configuration consistency validation.

Interprets optional `publication_keywords` as exact dataset dimension filters
(e.g., Metric, Season, Year, Geography) for structured sources such as UPAg,
while retaining unrecognized tokens as textual keywords.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


# Verified exact alias tables for UPAg Area & Productivity dimensions
UPAG_METRIC_ALIASES: Dict[str, str] = {
    "area": "Area",
    "production": "Production",
    "prod": "Production",
    "yield": "Yield",
    "productivity": "Yield",
}

UPAG_SEASON_ALIASES: Dict[str, str] = {
    "kharif": "Kharif",
    "rabi": "Rabi",
    "summer": "Summer",
    "total": "Total",
    "all seasons": "Total",
}

UPAG_GRANULARITY_ALIASES: Dict[str, str] = {
    "state": "state",
    "state-wise": "state",
    "statewise": "state",
    "state level": "state",
    "district": "district",
    "district-wise": "district",
    "districtwise": "district",
    "district level": "district",
}

UPAG_DISPLAY_MODE_ALIASES: Dict[str, str] = {
    "by value": "By Value",
    "by percentage variation": "By Percentage Variation",
    "by % variation": "By Percentage Variation",
}

_YEAR_RE = re.compile(r"^(\d{4}(?:-\d{2,4})?)$")


@dataclass
class DatasetDimensions:
    """Structured dataset dimensions extracted from configuration and keywords."""

    metric: Optional[str] = None
    crop: Optional[str] = None
    season: Optional[str] = None
    year: Optional[str] = None
    uom: Optional[str] = None
    granularity: Optional[str] = None
    display_mode: Optional[str] = None
    textual_keywords: List[str] = field(default_factory=list)
    dimension_sources: Dict[str, str] = field(default_factory=dict)

    def has_structured_constraints(self) -> bool:
        return any(
            v is not None
            for v in (self.metric, self.crop, self.season, self.year, self.uom, self.granularity, self.display_mode)
        )


class PublicationKeywordResolver:
    """Extracts structured dataset dimensions from optional publication keywords."""

    @classmethod
    def _tokenize_keywords(cls, publication_keywords: Optional[str]) -> List[str]:
        if not publication_keywords or not isinstance(publication_keywords, str):
            return []
        raw = publication_keywords.strip()
        if not raw:
            return []
        # Split on commas, semicolons, pipes, or newlines first
        segments = [s.strip() for s in re.split(r"[,;|\n]+", raw) if s.strip()]
        tokens: List[str] = []
        for seg in segments:
            seg_l = re.sub(r"\s+", " ", seg).lower()
            # Keep recognized multi-word phrases intact
            if (
                seg_l in UPAG_SEASON_ALIASES
                or seg_l in UPAG_GRANULARITY_ALIASES
                or seg_l in UPAG_DISPLAY_MODE_ALIASES
                or seg_l in UPAG_METRIC_ALIASES
            ):
                tokens.append(seg)
            else:
                # Also check individual words if segment has spaces (e.g. "production kharif")
                parts = [p.strip() for p in seg.split() if p.strip()]
                if len(parts) > 1 and all(
                    p.lower() in UPAG_METRIC_ALIASES
                    or p.lower() in UPAG_SEASON_ALIASES
                    or p.lower() in UPAG_GRANULARITY_ALIASES
                    or bool(_YEAR_RE.match(p))
                    for p in parts
                ):
                    tokens.extend(parts)
                else:
                    tokens.append(seg)
        return tokens

    @classmethod
    def resolve(
        cls,
        publication_title: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        table_name: Optional[str] = None,
        url: Optional[str] = None,
        source_adapter: Optional[Any] = None,
        dashboard_parameters: Optional[Any] = None,
    ) -> DatasetDimensions:
        """Resolve keyword intent into structured dataset dimensions + remaining textual keywords."""
        dims = DatasetDimensions()

        # 1. Seed from explicit dashboard_parameters if present
        raw_params: Dict[str, Any] = {}
        if isinstance(dashboard_parameters, dict):
            raw_params = dict(dashboard_parameters)
        elif isinstance(dashboard_parameters, str) and dashboard_parameters.strip():
            try:
                parsed = json.loads(dashboard_parameters)
                if isinstance(parsed, dict):
                    raw_params = parsed
            except Exception:
                pass

        if raw_params.get("metric"):
            dims.metric = str(raw_params["metric"]).strip()
            dims.dimension_sources["metric"] = "dashboard_parameters"
        if raw_params.get("crop"):
            dims.crop = str(raw_params["crop"]).strip()
            dims.dimension_sources["crop"] = "dashboard_parameters"
        if raw_params.get("season"):
            dims.season = str(raw_params["season"]).strip()
            dims.dimension_sources["season"] = "dashboard_parameters"
        if raw_params.get("year") and str(raw_params["year"]).strip().upper() != "LATEST":
            dims.year = str(raw_params["year"]).strip()
            dims.dimension_sources["year"] = "dashboard_parameters"
        if raw_params.get("uom"):
            dims.uom = str(raw_params["uom"]).strip()
            dims.dimension_sources["uom"] = "dashboard_parameters"
        if raw_params.get("granularity"):
            dims.granularity = str(raw_params["granularity"]).strip().lower()
            dims.dimension_sources["granularity"] = "dashboard_parameters"
        if raw_params.get("display_mode") or raw_params.get("filter"):
            dims.display_mode = str(raw_params.get("display_mode") or raw_params.get("filter")).strip()
            dims.dimension_sources["display_mode"] = "dashboard_parameters"

        # 2. Parse publication_keywords — keyword-derived dimensions take precedence over stale/default params
        for tok in cls._tokenize_keywords(publication_keywords):
            tok_l = re.sub(r"\s+", " ", tok.strip()).lower()
            if tok_l in UPAG_METRIC_ALIASES:
                dims.metric = UPAG_METRIC_ALIASES[tok_l]
                dims.dimension_sources["metric"] = "keyword"
            elif tok_l in UPAG_SEASON_ALIASES:
                dims.season = UPAG_SEASON_ALIASES[tok_l]
                dims.dimension_sources["season"] = "keyword"
            elif tok_l in UPAG_GRANULARITY_ALIASES:
                dims.granularity = UPAG_GRANULARITY_ALIASES[tok_l]
                dims.dimension_sources["granularity"] = "keyword"
            elif tok_l in UPAG_DISPLAY_MODE_ALIASES:
                dims.display_mode = UPAG_DISPLAY_MODE_ALIASES[tok_l]
                dims.dimension_sources["display_mode"] = "keyword"
            elif _YEAR_RE.match(tok.strip()):
                dims.year = tok.strip()
                dims.dimension_sources["year"] = "keyword"
            else:
                dims.textual_keywords.append(tok.strip())

        return dims


def extract_candidate_dimensions(candidate: Any) -> Dict[str, Optional[str]]:
    """Extract structured dimensions (metric, season, year, crop) from a candidate object or dict."""
    if isinstance(candidate, dict):
        title = str(candidate.get("title") or "")
        raw_meta = candidate.get("raw_metadata") or {}
    else:
        title = str(getattr(candidate, "title", "") or "")
        raw_meta = getattr(candidate, "raw_metadata", None) or {}

    eff = raw_meta.get("effective_filters") if isinstance(raw_meta, dict) else None
    metric: Optional[str] = None
    season: Optional[str] = None
    year: Optional[str] = None
    crop: Optional[str] = None

    if isinstance(eff, dict):
        metric = str(eff.get("metric") or "").strip() or None
        season = str(eff.get("season") or "").strip() or None
        year = str(eff.get("year") or "").strip() or None
        crop = str(eff.get("crop") or "").strip() or None

    # Fallback: parse standard UPAg title format "UPAg Area & Productivity - <Crop> (<Metric>, <Season>, <Year>)"
    if not (metric and season and year):
        m = re.search(
            r"UPAg\s+Area\s*&\s*Productivity\s*-\s*(.+?)\s*\(([^,]+),\s*([^,]+),\s*([^)]+)\)",
            title,
            re.IGNORECASE,
        )
        if m:
            crop = crop or m.group(1).strip()
            metric = metric or m.group(2).strip()
            season = season or m.group(3).strip()
            year = year or m.group(4).strip()

    # Fallback: detect explicit metric word in structured title
    if not metric and title:
        for kw, canonical in (("production", "Production"), ("yield", "Yield"), ("area", "Area")):
            if re.search(rf"\b{kw}\b", title, re.IGNORECASE):
                # Avoid false match on "Area & Productivity" dashboard prefix
                cleaned_title = re.sub(r"UPAg\s+Area\s*&\s*Productivity", "", title, flags=re.IGNORECASE)
                if re.search(rf"\b{kw}\b", cleaned_title, re.IGNORECASE):
                    metric = canonical
                    break

    return {"metric": metric, "season": season, "year": year, "crop": crop}


def validate_candidate_dimensions(
    candidate: Any,
    resolved_dims: DatasetDimensions,
    publication_target: Optional[str] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Validate a candidate against keyword-derived structured dimensions.

    Returns (is_valid, error_code, user_friendly_reason).
    """
    cand_dims = extract_candidate_dimensions(candidate)
    target_label = (publication_target or cand_dims.get("crop") or "Requested dataset").strip()

    # Enforce metric constraint when derived from keyword or explicit structured filter
    if resolved_dims.metric and resolved_dims.dimension_sources.get("metric") in ("keyword", "dashboard_parameters"):
        cand_metric = cand_dims.get("metric")
        if cand_metric and cand_metric.strip().lower() != resolved_dims.metric.strip().lower():
            msg = (
                f"Candidate rejected: metric mismatch.\n\n"
                f"Requested:\n{target_label} — {resolved_dims.metric}\n\n"
                f"Candidate:\n{cand_dims.get('crop') or target_label} — {cand_metric}\n\n"
                f"The candidate does not match the configured publication keyword."
            )
            return False, "METRIC_MISMATCH", msg

    # Enforce season constraint when derived from keyword or explicit structured filter
    if resolved_dims.season and resolved_dims.dimension_sources.get("season") in ("keyword", "dashboard_parameters"):
        cand_season = cand_dims.get("season")
        if cand_season and cand_season.strip().lower() != resolved_dims.season.strip().lower():
            msg = (
                f"Candidate rejected: season mismatch. "
                f"Requested '{resolved_dims.season}', candidate had '{cand_season}'."
            )
            return False, "SEASON_MISMATCH", msg

    # Enforce year constraint when derived from keyword or explicit structured filter
    if resolved_dims.year and resolved_dims.dimension_sources.get("year") in ("keyword", "dashboard_parameters"):
        cand_year = cand_dims.get("year")
        if cand_year and cand_year.upper() != "LATEST" and cand_year.strip().lower() != resolved_dims.year.strip().lower():
            msg = (
                f"Candidate rejected: reporting year mismatch. "
                f"Requested '{resolved_dims.year}', candidate had '{cand_year}'."
            )
            return False, "YEAR_MISMATCH", msg

    return True, None, None


def validate_source_organization_consistency(
    organization: Optional[str],
    url: Optional[str],
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Detect obvious organization/domain mismatches before acquisition.

    Returns (is_valid, error_code, detail_message).
    """
    org = (organization or "").strip()
    raw_url = (url or "").strip()
    if not org or not raw_url:
        return True, None, None

    org_l = org.lower()
    if org_l in {"government data portal", "auto", "unknown"}:
        return True, None, None

    parsed = urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
    host = (parsed.netloc or "").lower()

    # UPAg domain consistency
    if host in {"upag.gov.in", "www.upag.gov.in", "dash.upag.gov.in", "data.upag.gov.in"}:
        mismatched_orgs = (
            "ministry of education",
            "udise",
            "reserve bank of india",
            "rbi",
            "mospi",
            "ministry of statistics",
            "census of india",
            "department of telecommunications",
        )
        if any(m in org_l for m in mismatched_orgs):
            return (
                False,
                "SOURCE_CONFIGURATION_INVALID",
                f"SOURCE_CONFIGURATION_INVALID: Organization '{org}' is inconsistent with UPAg URL '{raw_url}'. "
                "Expected 'Unified Portal for Agricultural Statistics' or 'Ministry of Agriculture & Farmers Welfare'.",
            )

    # UDISE+ domain consistency
    if "udiseplus.gov.in" in host:
        if any(m in org_l for m in ("upag", "agricultural statistics", "reserve bank of india", "mospi")):
            return (
                False,
                "SOURCE_CONFIGURATION_INVALID",
                f"SOURCE_CONFIGURATION_INVALID: Organization '{org}' is inconsistent with UDISE+ URL '{raw_url}'.",
            )

    # RBI domain consistency
    if "rbi.org.in" in host:
        if any(m in org_l for m in ("ministry of education", "udise", "upag")):
            return (
                False,
                "SOURCE_CONFIGURATION_INVALID",
                f"SOURCE_CONFIGURATION_INVALID: Organization '{org}' is inconsistent with RBI URL '{raw_url}'.",
            )

    return True, None, None


__all__ = [
    "DatasetDimensions",
    "PublicationKeywordResolver",
    "UPAG_DISPLAY_MODE_ALIASES",
    "UPAG_GRANULARITY_ALIASES",
    "UPAG_METRIC_ALIASES",
    "UPAG_SEASON_ALIASES",
    "extract_candidate_dimensions",
    "validate_candidate_dimensions",
    "validate_source_organization_consistency",
]
