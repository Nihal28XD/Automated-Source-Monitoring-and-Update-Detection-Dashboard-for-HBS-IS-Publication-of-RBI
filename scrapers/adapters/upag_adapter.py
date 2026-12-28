"""UPAg (Unified Portal for Agricultural Statistics) dynamic dashboard adapter.

Supports automated acquisition from https://upag.gov.in/area-productivity
(embedded Plotly Dash app at https://dash.upag.gov.in/areaproductivitydash)
with 4-tier priority:
  Method 1: Official authorized UPAg API Data Share (https://data.upag.gov.in)
  Method 2: Dashboard Dash data callback (https://dash.upag.gov.in/_dash-update-component)
  Method 3: Playwright Download Data control (in-memory CSV capture, zero permanent storage)
  Method 4: Controlled browser/manual recovery diagnostics (no SSL/CAPTCHA/WAF bypass)
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from config.settings import settings
from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.http_client import ProductionHTTPClient
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)

UPAG_PORTAL_URL = "https://upag.gov.in/area-productivity"
UPAG_DASH_BASE_URL = "https://dash.upag.gov.in"
UPAG_DASH_UPDATE_URL = f"{UPAG_DASH_BASE_URL}/_dash-update-component"
UPAG_OPENAPI_BASE_URL = "https://data.upag.gov.in"

from utils.security import get_max_download_size_bytes

MAX_UPAG_ARTIFACT_BYTES = get_max_download_size_bytes()

# Canonical mapping from HBS table crop names/targets to UPAg dashboard crop options
UPAG_CROP_ALIASES: Dict[str, str] = {
    "rice": "Rice",
    "wheat": "Wheat",
    "maize": "Maize",
    "barley": "Barley",
    "jowar": "Jowar",
    "bajra": "Bajra",
    "ragi": "Ragi",
    "small millets": "Small Millets",
    "shree anna /nutri cereals": "Shree Anna /Nutri Cereals",
    "nutri/coarse cereals": "Nutri/Coarse Cereals",
    "coarse cereals": "Nutri/Coarse Cereals",
    "cereals": "Cereals",
    "tur": "Tur",
    "gram": "Gram",
    "urad": "Urad",
    "moong": "Moong",
    "lentil": "Lentil",
    "other pulses": "Other Pulses",
    "pulses": "Total Pulses",
    "total pulses": "Total Pulses",
    "total food grains": "Total Food Grains",
    "total foodgrains": "Total Food Grains",
    "foodgrains": "Total Food Grains",
    "groundnut": "Groundnut",
    "castorseed": "Castorseed",
    "sesamum": "Sesamum",
    "nigerseed": "Nigerseed",
    "soybean": "Soybean",
    "sunflower": "Sunflower",
    "rapeseed & mustard": "Rapeseed & Mustard",
    "linseed": "Linseed",
    "safflower": "Safflower",
    "oilseeds": "Total Oil Seeds",
    "total oilseeds": "Total Oil Seeds",
    "total oil seeds": "Total Oil Seeds",
    "sugarcane": "Sugarcane",
    "cotton": "Cotton",
    "cotton(lint)": "Cotton",
    "cotton (lint)": "Cotton",
    "jute": "Jute",
    "mesta": "Mesta",
    "jute & mesta": "Jute & Mesta",
    "raw jute & mesta": "Jute & Mesta",
    "tobacco": "Tobacco",
    "sannhemp": "Sannhemp",
    "guarseed": "Guarseed",
}

UPAG_SUPPORTED_CROPS: Tuple[str, ...] = (
    "Rice",
    "Wheat",
    "Maize",
    "Barley",
    "Jowar",
    "Bajra",
    "Ragi",
    "Small Millets",
    "Shree Anna /Nutri Cereals",
    "Nutri/Coarse Cereals",
    "Cereals",
    "Tur",
    "Gram",
    "Urad",
    "Moong",
    "Lentil",
    "Other Pulses",
    "Total Pulses",
    "Total Food Grains",
    "Groundnut",
    "Castorseed",
    "Sesamum",
    "Nigerseed",
    "Soybean",
    "Sunflower",
    "Rapeseed & Mustard",
    "Linseed",
    "Safflower",
    "Total Oil Seeds",
    "Sugarcane",
    "Cotton",
    "Jute",
    "Mesta",
    "Jute & Mesta",
    "Tobacco",
    "Sannhemp",
    "Guarseed",
)
_UPAG_SUPPORTED_CROPS_MAP: Dict[str, str] = {c.lower(): c for c in UPAG_SUPPORTED_CROPS}


def canonicalize_upag_crop(raw_crop: str) -> str:
    """Resolve crop name/alias to the exact UPAg dashboard crop selector option."""
    cleaned = re.sub(r"\s+", " ", (raw_crop or "").strip())
    if not cleaned:
        return "Rice"
    low = cleaned.lower()
    if low in UPAG_CROP_ALIASES:
        return UPAG_CROP_ALIASES[low]
    if low in _UPAG_SUPPORTED_CROPS_MAP:
        return _UPAG_SUPPORTED_CROPS_MAP[low]
    return cleaned


def is_supported_upag_crop(crop: str) -> bool:
    """Return True if the resolved crop exists in the UPAg Area & Productivity crop selector."""
    return canonicalize_upag_crop(crop).lower() in _UPAG_SUPPORTED_CROPS_MAP


UPAG_UOM_VALUE_MAP: Dict[str, str] = {
    "(Ha/Tonnes)": "('Ha', 'Tonnes', 'Kg/Ha')",
    "Thousand (Ha/Tonnes)": "('Thousand Ha', 'Thousand Tonnes', 'Kg/Ha')",
    "Lakh (Ha/Tonnes)": "('Lakh Ha', 'Lakh Tonnes', 'Kg/Ha')",
    "Million (Ha/Tonnes)": "('Million Ha', 'Million Tonnes', 'Kg/Ha')",
}


@dataclass
class UPAgFilterConfig:
    """Resolved filter configuration for a UPAg Area & Productivity query."""

    route: str = "/area-productivity"
    year: str = "LATEST"  # e.g., "2026-27", "2025-26", or "LATEST"
    crop: str = "Rice"
    season: str = "Total"
    metric: str = "Yield"
    uom: str = "Lakh (Ha/Tonnes)"
    display_mode: str = "By Value"  # "By Value" | "By Percentage Variation"
    granularity: str = "state"  # "state" | "district"
    location_filter: Optional[str] = None
    explicit_year: bool = False

    def year_slider_value(self, resolved_year: Optional[str] = None) -> int:
        """Convert '2026-27' or '2026' into the integer year slider value (2026)."""
        yr = (resolved_year or self.year or "2026-27").strip()
        m = re.match(r"^(\d{4})", yr)
        if m:
            return int(m.group(1))
        return 2026

    @property
    def uom_internal_value(self) -> str:
        """Return Dash internal tuple string for the selected UOM."""
        if self.uom.startswith("(") and "'" in self.uom:
            return self.uom
        return UPAG_UOM_VALUE_MAP.get(self.uom, "('Lakh Ha', 'Lakh Tonnes', 'Kg/Ha')")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": "UPAg",
            "dashboard": "Area & Productivity",
            "route": self.route,
            "year": self.year,
            "crop": self.crop,
            "season": self.season,
            "metric": self.metric,
            "uom": self.uom,
            "display_mode": self.display_mode,
            "granularity": self.granularity,
            "location_filter": self.location_filter,
        }

    def identity_key(self) -> str:
        """Deterministic identity key for shared acquisition grouping."""
        loc = (self.location_filter or "ALL").strip().lower()
        return (
            f"upag::area-productivity"
            f"::year={self.year.strip().lower()}"
            f"::crop={self.crop.strip().lower()}"
            f"::season={self.season.strip().lower()}"
            f"::metric={self.metric.strip().lower()}"
            f"::uom={self.uom.strip().lower()}"
            f"::mode={self.display_mode.strip().lower()}"
            f"::gran={self.granularity.strip().lower()}"
            f"::loc={loc}"
        )


def _normalize_numeric_str(raw: Any) -> Optional[str]:
    """Normalize numeric values consistently while preserving meaningful precision."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in {"null", "none", "na", "n/a", "-", "--", "nan"}:
        return None
    s_clean = s.replace(",", "")
    try:
        d = Decimal(s_clean)
        if not d.is_finite():
            return None
        norm = d.normalize()
        txt = format(norm, "f")
        if "." in txt:
            txt = txt.rstrip("0").rstrip(".")
        return txt if txt != "-0" else "0"
    except (InvalidOperation, ValueError):
        return s


def _normalize_state_name(raw: Any) -> str:
    """Normalize state/UT identifier for deterministic hashing."""
    if raw is None:
        return ""
    return re.sub(r"\s+", " ", str(raw).strip()).title()


def normalize_upag_dataset(
    raw_bytes: bytes,
    filters: UPAgFilterConfig,
    content_format: str = "CSV",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Parse and normalize UPAg CSV or JSON dataset into canonical records + metadata.

    Raises ValueError if the payload is HTML, empty, malformed, or lacks geographic coverage.
    """
    if not raw_bytes or len(raw_bytes) == 0:
        raise ValueError("EMPTY_DATASET: Downloaded UPAg payload is empty (0 bytes).")
    if len(raw_bytes) > MAX_UPAG_ARTIFACT_BYTES:
        raise ValueError(f"ARTIFACT_TOO_LARGE: Payload exceeds {MAX_UPAG_ARTIFACT_BYTES} bytes.")

    stripped = raw_bytes.lstrip()
    if (
        stripped.startswith(b"<!doctype")
        or stripped.startswith(b"<!DOCTYPE")
        or stripped.startswith(b"<html")
        or stripped.startswith(b"<HTML")
    ):
        raise ValueError("INVALID_HTML_RESPONSE: Received HTML markup instead of UPAg statistical dataset.")

    records: List[Dict[str, Any]] = []
    source_label: Optional[str] = None
    value_col_name: Optional[str] = None
    detected_year: Optional[str] = None

    fmt = content_format.upper()
    if fmt == "JSON" or stripped.startswith(b"{") or stripped.startswith(b"["):
        try:
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except Exception as exc:
            raise ValueError(f"INVALID_JSON_DATASET: Failed to parse JSON: {exc}") from exc

        rows_raw: List[Dict[str, Any]]
        if isinstance(parsed, list):
            rows_raw = [r for r in parsed if isinstance(r, dict)]
        elif isinstance(parsed, dict):
            rows_raw = (
                parsed.get("records")
                or parsed.get("data")
                or parsed.get("rows")
                or []
            )
            if not isinstance(rows_raw, list):
                rows_raw = []
        else:
            rows_raw = []

        if not rows_raw:
            raise ValueError("EMPTY_DATASET: JSON dataset contains 0 records.")

        for row in rows_raw:
            state = _normalize_state_name(
                row.get("statename") or row.get("state_name") or row.get("state") or row.get("State")
            )
            district = row.get("districtname") or row.get("district_name") or row.get("district")
            crop = str(row.get("cropname") or row.get("crop") or filters.crop).strip()
            year = str(row.get("cropyear") or row.get("year") or filters.year).strip()
            season = str(row.get("seasonname") or row.get("season") or filters.season).strip()
            if not detected_year and year and year != "LATEST":
                detected_year = year

            # Locate value field
            val = None
            for k, v in row.items():
                kl = k.lower()
                if kl in {"value", "val", "yield", "production", "area", "percentage_variation"} or any(
                    m in kl for m in ("area", "production", "yield", "variation")
                ):
                    val = _normalize_numeric_str(v)
                    value_col_name = value_col_name or k
                    break
            if not state:
                continue
            rec: Dict[str, Any] = {
                "state": state,
                "crop": crop,
                "year": year,
                "season": season,
                "metric": filters.metric,
                "uom": filters.uom,
                "display_mode": filters.display_mode,
                "value": val,
            }
            if district:
                rec["district"] = _normalize_state_name(district)
            records.append(rec)
    else:
        text_data = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text_data))
        if not reader.fieldnames:
            raise ValueError("EMPTY_DATASET: CSV has no header columns.")

        fieldnames = [fn.strip() for fn in reader.fieldnames if fn]
        lower_map = {fn.lower(): fn for fn in fieldnames}

        state_col = lower_map.get("statename") or lower_map.get("state_name") or lower_map.get("state")
        district_col = lower_map.get("districtname") or lower_map.get("district_name") or lower_map.get("district")
        crop_col = lower_map.get("cropname") or lower_map.get("crop")
        year_col = lower_map.get("cropyear") or lower_map.get("year")
        season_col = lower_map.get("seasonname") or lower_map.get("season")
        src_col = lower_map.get("source")

        if not state_col or not year_col:
            raise ValueError(
                f"SCHEMA_CHANGED: Expected state/year columns missing in CSV headers {fieldnames}."
            )

        # Value column is typically e.g. 'Yield (Kg/Ha)', 'Production (Lakh Tonnes)', 'Area (Lakh Ha)', etc.
        excluded_cols = {
            state_col,
            district_col,
            crop_col,
            year_col,
            season_col,
            src_col,
            lower_map.get("majorcrops"),
        }
        val_candidates = [fn for fn in fieldnames if fn not in excluded_cols]
        if not val_candidates:
            raise ValueError(f"SCHEMA_CHANGED: No statistical value column found in CSV headers {fieldnames}.")
        value_col_name = val_candidates[0]

        for row in reader:
            state = _normalize_state_name(row.get(state_col))
            if not state:
                continue
            crop = str(row.get(crop_col) or filters.crop).strip() if crop_col else filters.crop
            year = str(row.get(year_col) or filters.year).strip()
            season = str(row.get(season_col) or filters.season).strip() if season_col else filters.season
            if not detected_year and year and year != "LATEST":
                detected_year = year
            if not source_label and src_col and row.get(src_col):
                source_label = str(row.get(src_col)).strip()

            val = _normalize_numeric_str(row.get(value_col_name))
            rec = {
                "state": state,
                "crop": crop,
                "year": year,
                "season": season,
                "metric": filters.metric,
                "uom": filters.uom,
                "display_mode": filters.display_mode,
                "value": val,
            }
            if district_col and row.get(district_col):
                rec["district"] = _normalize_state_name(row.get(district_col))
            records.append(rec)

    if not records:
        raise ValueError("EMPTY_DATASET: No valid statistical rows extracted from UPAg dataset.")

    # Validate returned dataset identity matches requested filters
    expected_crop_l = canonicalize_upag_crop(filters.crop).strip().lower()
    mismatched_crops = {
        r["crop"]
        for r in records
        if r.get("crop") and canonicalize_upag_crop(r["crop"]).strip().lower() != expected_crop_l
    }
    if mismatched_crops:
        raise ValueError(
            f"CROP_MISMATCH: Requested crop {filters.crop!r}, but dataset contained {sorted(mismatched_crops)}."
        )

    expected_season_l = filters.season.strip().lower()
    mismatched_seasons = {r["season"] for r in records if r.get("season") and r["season"].strip().lower() != expected_season_l}
    if mismatched_seasons:
        raise ValueError(
            f"SEASON_MISMATCH: Requested season {filters.season!r}, but dataset contained {sorted(mismatched_seasons)}."
        )

    if filters.explicit_year:
        expected_yr_l = filters.year.strip().lower()
        mismatched_years = {r["year"] for r in records if r.get("year") and r["year"].strip().lower() != expected_yr_l}
        if mismatched_years:
            raise ValueError(
                f"YEAR_MISMATCH: Requested year {filters.year!r}, but dataset contained {sorted(mismatched_years)}."
            )

    if value_col_name:
        vcl = value_col_name.lower()
        metric_l = filters.metric.strip().lower()
        if metric_l in {"area", "production", "yield"} and metric_l not in vcl and "variation" not in vcl and "val" not in vcl:
            raise ValueError(
                f"METRIC_MISMATCH: Requested metric {filters.metric!r}, but dataset value column was {value_col_name!r}."
            )

    # Validate geographic coverage: state-level dataset must not be just a top-5 card or single state
    unique_states = {r["state"] for r in records if r.get("state") and r["state"].lower() != "all india"}
    if filters.granularity == "state" and len(unique_states) < 5:
        raise ValueError(
            f"INCOMPLETE_DATASET: Expected broad state-level coverage, got only {len(unique_states)} states."
        )

    # Sort deterministically using stable identifiers
    records.sort(
        key=lambda r: (
            r.get("year") or "",
            r.get("crop") or "",
            r.get("season") or "",
            r.get("state") or "",
            r.get("district") or "",
        )
    )

    meta = {
        "record_count": len(records),
        "unique_states_count": len(unique_states),
        "has_all_india": any(r["state"].lower() == "all india" for r in records),
        "value_column": value_col_name,
        "detected_year": detected_year or filters.year,
        "source_label": source_label or "DA&FW",
        "granularity": filters.granularity,
    }
    return records, meta


def compute_upag_content_hash(
    records: List[Dict[str, Any]],
    filters: UPAgFilterConfig,
) -> str:
    """Compute canonical SHA-256 content hash of normalized UPAg dataset + filter identity."""
    canonical_payload = {
        "identity": {
            "source": "UPAg",
            "route": filters.route,
            "crop": filters.crop.strip(),
            "season": filters.season.strip(),
            "metric": filters.metric.strip(),
            "uom": filters.uom.strip(),
            "display_mode": filters.display_mode.strip(),
            "granularity": filters.granularity.strip(),
        },
        "records": records,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class UPAgDiscoveryAdapter(BaseDiscoveryAdapter):
    """Dedicated adapter for UPAg dynamic dashboards (Area & Productivity)."""

    def __init__(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        target_url: Optional[str] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(source, hbs_table=hbs_table, target_url=target_url, http_client=http_client, **kwargs)
        self.discovery_method: str = "DASHBOARD_DATA_API"

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Recognize upag.gov.in, www.upag.gov.in, dash.upag.gov.in, and /area-productivity."""
        url = ""
        if isinstance(url_or_source, str):
            url = url_or_source
        elif isinstance(url_or_source, Source):
            url = getattr(url_or_source, "source_url", "") or ""
        elif hasattr(url_or_source, "monitoring_endpoint_url"):
            url = getattr(url_or_source, "monitoring_endpoint_url", "") or getattr(url_or_source, "website_url", "") or ""

        url_l = url.strip().lower()
        if not url_l:
            return False

        parsed = urlparse(url_l if "://" in url_l else f"https://{url_l}")
        host = parsed.netloc.lower()
        path = parsed.path.lower()

        if host in {"upag.gov.in", "www.upag.gov.in", "dash.upag.gov.in", "data.upag.gov.in"}:
            return True
        if "/area-productivity" in path or "/areaproductivitydash" in path:
            return "upag.gov.in" in host or host == ""
        return False

    def resolve_filters(self) -> UPAgFilterConfig:
        """Extract and validate UPAg filter configuration from table metadata."""
        raw_params: Dict[str, Any] = {}
        dash_params_raw = getattr(self.hbs_table, "dashboard_parameters", None) if self.hbs_table else None
        if isinstance(dash_params_raw, dict):
            raw_params = dict(dash_params_raw)
        elif isinstance(dash_params_raw, str) and dash_params_raw.strip():
            try:
                parsed = json.loads(dash_params_raw)
                if isinstance(parsed, dict):
                    raw_params = parsed
            except Exception:
                pass

        table_name = (getattr(self.hbs_table, "table_name", None) or "").strip()
        pub_target = (getattr(self.hbs_table, "publication_target", None) or "").strip()
        pub_kw_raw = (getattr(self.hbs_table, "publication_keywords", None) or "").strip() if self.hbs_table else ""

        from scrapers.keyword_resolver import PublicationKeywordResolver
        kw_dims = PublicationKeywordResolver.resolve(
            publication_title=pub_target,
            publication_keywords=pub_kw_raw,
            table_name=table_name,
            url=self.target_url,
            dashboard_parameters=raw_params,
        )

        # Route check
        parsed_url = urlparse(self.target_url or UPAG_PORTAL_URL)
        route = parsed_url.path.rstrip("/") or "/area-productivity"
        if route == "":
            route = "/area-productivity"

        # Metric resolution: keyword dimension -> explicit dashboard_parameters -> table_name inference -> default Yield
        if kw_dims.metric and kw_dims.dimension_sources.get("metric") == "keyword":
            metric = kw_dims.metric
        else:
            metric = raw_params.get("metric")
            if not metric:
                tn_l = table_name.lower()
                if "production" in tn_l:
                    metric = "Production"
                elif "area" in tn_l:
                    metric = "Area"
                elif "yield" in tn_l:
                    metric = "Yield"
                else:
                    metric = "Yield"

        # Crop resolution: explicit -> table_name -> publication_target -> alias map
        raw_crop = raw_params.get("crop")
        if not raw_crop:
            # Prefer specific crop after '-' in table_name if publication_target is stale (e.g. Table 059 Wheat had target=Rice)
            if " - " in table_name:
                raw_crop = table_name.split(" - ", 1)[1].strip()
            elif "total foodgrains" in table_name.lower():
                raw_crop = "Total Food Grains"
            elif pub_target:
                raw_crop = pub_target
            else:
                raw_crop = "Rice"

        crop = canonicalize_upag_crop(raw_crop)

        # Year resolution: keyword dimension -> dashboard_parameters -> reporting_period -> LATEST
        if kw_dims.year and kw_dims.dimension_sources.get("year") == "keyword":
            raw_year = kw_dims.year
        else:
            raw_year = str(raw_params.get("year") or "").strip()
            if not raw_year and self.hbs_table:
                rep_period = str(getattr(self.hbs_table, "reporting_period", None) or "").strip()
                if re.match(r"^\d{4}(?:-\d{2,4})?$", rep_period):
                    raw_year = rep_period
        explicit_year = bool(raw_year and raw_year.upper() != "LATEST")
        year = raw_year if raw_year else "LATEST"

        # Season/Granularity/Display mode: keyword dimension -> dashboard_parameters -> default
        if kw_dims.season and kw_dims.dimension_sources.get("season") == "keyword":
            season = kw_dims.season
        else:
            season = str(raw_params.get("season") or "").strip() or "Total"
        uom = str(raw_params.get("uom") or "Lakh (Ha/Tonnes)").strip()
        if kw_dims.display_mode and kw_dims.dimension_sources.get("display_mode") == "keyword":
            display_mode = kw_dims.display_mode
        else:
            display_mode = str(raw_params.get("display_mode") or raw_params.get("filter") or "By Value").strip()
        if display_mode.lower() in {"by % variation", "percentage", "by percentage variation"}:
            display_mode = "By Percentage Variation"
        if kw_dims.granularity and kw_dims.dimension_sources.get("granularity") == "keyword":
            granularity = kw_dims.granularity
        else:
            granularity = str(raw_params.get("granularity") or "state").strip().lower()
        location_filter = raw_params.get("location_filter")

        return UPAgFilterConfig(
            route=route,
            year=year,
            crop=crop,
            season=season,
            metric=metric,
            uom=uom,
            display_mode=display_mode,
            granularity=granularity,
            location_filter=location_filter,
            explicit_year=explicit_year,
        )

    def discover(self) -> DiscoveryResult:
        """Execute 4-tier UPAg acquisition pipeline."""
        parsed_url = urlparse(self.target_url or "")
        path_l = (parsed_url.path or "").lower().rstrip("/")
        table_name_l = (getattr(self.hbs_table, "table_name", None) or "").lower()

        # Guard against non-UPAg tables erroneously pointing to https://upag.gov.in root
        if path_l in {"", "/"} and any(
            k in table_name_l for k in ("scheduled commercial banks", "regional rural banks", "credit-deposit")
        ):
            self.diagnostics.failure_reason = "CONFIGURATION_ERROR"
            return DiscoveryResult(
                success=False,
                status="CONFIGURATION_ERROR",
                diagnostics=self.diagnostics,
                remarks="CONFIGURATION_ERROR: Table monitors banking statistics rather than a UPAg agricultural dashboard.",
            )

        from scrapers.keyword_resolver import validate_source_organization_consistency
        org_to_check = (
            getattr(self.hbs_table, "organization", None)
            or getattr(self.source, "organization", None)
        )
        org_ok, org_code, org_msg = validate_source_organization_consistency(
            org_to_check, self.target_url or getattr(self.source, "source_url", None)
        )
        if not org_ok:
            self.diagnostics.failure_reason = org_code or "SOURCE_CONFIGURATION_INVALID"
            return DiscoveryResult(
                success=False,
                status="SOURCE_CONFIGURATION_INVALID",
                diagnostics=self.diagnostics,
                remarks=org_msg,
            )

        filters = self.resolve_filters()

        if not is_supported_upag_crop(filters.crop):
            self.diagnostics.failure_reason = "UNSUPPORTED_FILTER_COMBINATION"
            return DiscoveryResult(
                success=False,
                status="UNSUPPORTED_FILTER_COMBINATION",
                diagnostics=self.diagnostics,
                remarks=(
                    f"UNSUPPORTED_DATASET: Crop/dataset {filters.crop!r} is not available in the "
                    "UPAg Area & Productivity dashboard crop selector."
                ),
            )

        # Method 1: Official authorized UPAg API Data Share
        res1 = self._try_method_1_official_api(filters)
        if res1 is not None and res1.success:
            return res1

        # Method 2: Dashboard Dash data request (_dash-update-component)
        res2 = self._try_method_2_dash_callback(filters)
        if res2 is not None and res2.success:
            return res2

        # Method 3: Playwright Download Data control
        res3 = self._try_method_3_playwright_download(filters)
        if res3 is not None and res3.success:
            return res3

        # Method 4: Controlled failure diagnostics (no bypass)
        failure_status = (
            (res3.status if res3 and res3.status != "ERROR" else None)
            or (res2.status if res2 and res2.status != "ERROR" else None)
            or "BROWSER_REQUIRED"
        )
        failure_remark = (
            (res3.remarks if res3 else None)
            or (res2.remarks if res2 else None)
            or "UPAg automated acquisition methods did not succeed; manual browser inspection required."
        )
        self.diagnostics.failure_reason = failure_status
        return DiscoveryResult(
            success=False,
            status=failure_status,
            diagnostics=self.diagnostics,
            remarks=failure_remark,
        )

    def _build_success_result(
        self,
        raw_bytes: bytes,
        filters: UPAgFilterConfig,
        method_name: str,
        content_format: str = "CSV",
        filename: str = "Area_Productivity_map.csv",
        source_url: Optional[str] = None,
    ) -> DiscoveryResult:
        """Validate dataset, compute raw + canonical content hashes, and return DiscoveryResult."""
        records, meta = normalize_upag_dataset(raw_bytes, filters=filters, content_format=content_format)
        raw_hash = calculate_sha256(raw_bytes)
        content_hash = compute_upag_content_hash(records, filters=filters)

        effective_year = meta.get("detected_year") or filters.year
        effective_filters = filters.to_dict()
        effective_filters["year"] = effective_year

        title = f"UPAg Area & Productivity - {filters.crop} ({filters.metric}, {filters.season}, {effective_year})"
        doc_url = source_url or self.target_url or UPAG_PORTAL_URL

        candidate = {
            "title": title,
            "url": doc_url,
            "document_url": doc_url,
            "artifact_type": content_format.upper(),
            "file_name": filename,
            "file_size": len(raw_bytes),
            "file_hash": raw_hash,
            "content_hash": content_hash,
            "period": effective_year,
            "year": filters.year_slider_value(effective_year),
            "confidence_score": 1.0,
            "effective_filters": effective_filters,
            "record_count": meta["record_count"],
            "unique_states_count": meta["unique_states_count"],
            "geographic_coverage": f"{meta['unique_states_count']} states" + (" + All India" if meta["has_all_india"] else ""),
            "source_label": meta.get("source_label"),
        }

        self.discovery_method = method_name
        self.diagnostics.pages_examined += 1
        self.diagnostics.candidates_found = 1
        self.diagnostics.selected_candidate = candidate
        self.diagnostics.resolved_document_url = doc_url

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[candidate],
            selected_candidate=candidate,
            document_url=doc_url,
            raw_content=raw_bytes,
            diagnostics=self.diagnostics,
            remarks=f"Acquired {meta['record_count']} records ({candidate['geographic_coverage']}) via {method_name}.",
            discovery_method=method_name,
        )

    def _try_method_1_official_api(self, filters: UPAgFilterConfig) -> Optional[DiscoveryResult]:
        """Method 1: Official UPAg API Data Share (only when explicit credentials exist)."""
        username = getattr(settings, "upag_api_username", None) or os.environ.get("UPAG_API_USERNAME")
        password = getattr(settings, "upag_api_password", None) or os.environ.get("UPAG_API_PASSWORD")
        token = getattr(settings, "upag_api_token", None) or os.environ.get("UPAG_API_TOKEN")

        if not token and not (username and password):
            return None

        try:
            if not token:
                login_url = f"{UPAG_OPENAPI_BASE_URL}/v1/upag/api-data-share/login"
                resp = self.http_client.post(
                    login_url,
                    data={"username": username, "password": password},
                    timeout=15,
                )
                self.diagnostics.record_request(login_url, method="POST", status_code=resp.status_code)
                if resp.status_code != 200:
                    return None
                token = resp.json().get("access_token")
                if not token:
                    return None

            endpoint = (
                f"{UPAG_OPENAPI_BASE_URL}/v1/upag/api-data-share/apy/districtwise"
                if filters.granularity == "district"
                else f"{UPAG_OPENAPI_BASE_URL}/v1/upag/api-data-share/apy/statewise"
            )
            params: Dict[str, Any] = {
                "crop_name": filters.crop,
                "season_name": filters.season,
            }
            if filters.explicit_year:
                params["crop_year"] = filters.year

            data_resp = self.http_client.get(
                endpoint,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=20,
            )
            self.diagnostics.record_request(endpoint, method="GET", status_code=data_resp.status_code)
            if data_resp.status_code != 200 or not data_resp.content:
                return None

            return self._build_success_result(
                raw_bytes=data_resp.content,
                filters=filters,
                method_name="UPAG_OFFICIAL_API",
                content_format="JSON",
                filename="upag_api_statewise.json",
                source_url=endpoint,
            )
        except Exception as exc:
            self.logger.info("UPAg Method 1 (Official API) unavailable/failed: %s", exc)
            return None

    def _try_method_2_dash_callback(self, filters: UPAgFilterConfig) -> Optional[DiscoveryResult]:
        """Method 2: Acquire dataset directly via Dash _dash-update-component callback."""
        candidate_years = (
            [filters.year]
            if filters.explicit_year
            else ["2026-27", "2025-26", "2024-25"]
        )

        headers = {
            "Content-Type": "application/json",
            "Origin": UPAG_DASH_BASE_URL,
            "Referer": f"{UPAG_DASH_BASE_URL}/areaproductivitydash?hide=true",
        }

        last_err: Optional[str] = None
        for yr in candidate_years:
            yr_int = filters.year_slider_value(yr)
            payload = {
                "output": "..area-proc-dash-tab2-map-download.data..",
                "outputs": [{"id": "area-proc-dash-tab2-map-download", "property": "data"}],
                "inputs": [{"id": "area-proc-dash-tab2-map-download-button", "property": "n_clicks", "value": 1}],
                "changedPropIds": ["area-proc-dash-tab2-map-download-button.n_clicks"],
                "state": [
                    {"id": "area-proc-dash-year-slider", "property": "value", "value": yr_int},
                    {
                        "id": "area-proc-dash-filters-store",
                        "property": "data",
                        "value": {
                            "crop": filters.crop,
                            "season": filters.season,
                            "metric": filters.metric,
                            "uom": filters.uom_internal_value,
                            "filter": filters.display_mode,
                            "display": ["Trend"],
                            "from": "",
                            "to": "",
                        },
                    },
                    {"id": "area-proc-dash-tab2-map", "property": "style", "value": {"display": "block"}},
                    {"id": "area-proc-dash-common-temp-store", "property": "data", "value": []},
                    {"id": "area-proc-dash-metric-select", "property": "value", "value": filters.metric},
                    {"id": "area-proc-dash-season-select", "property": "value", "value": filters.season},
                    {"id": "area-proc-dash-crop-select", "property": "value", "value": filters.crop},
                    {"id": "area-proc-dash-uom-select", "property": "value", "value": filters.uom_internal_value},
                    {"id": "area-proc-dash-filter-radio", "property": "value", "value": filters.display_mode},
                    {"id": "url", "property": "search", "value": "?hide=true"},
                ],
            }

            try:
                resp = self.http_client.post(
                    UPAG_DASH_UPDATE_URL,
                    json=payload,
                    headers=headers,
                    timeout=25,
                )
                self.diagnostics.record_request(
                    UPAG_DASH_UPDATE_URL,
                    method="POST",
                    status_code=resp.status_code,
                    payload={"year": yr, "crop": filters.crop, "season": filters.season, "metric": filters.metric},
                )
                if resp.status_code == 403:
                    return DiscoveryResult(
                        success=False,
                        status="ACCESS_RESTRICTED",
                        diagnostics=self.diagnostics,
                        remarks="ACCESS_RESTRICTED: UPAg dashboard callback returned HTTP 403.",
                    )
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code} for year={yr}, crop={filters.crop}"
                    continue

                body = resp.json()
                dl_data = (
                    body.get("response", {})
                    .get("area-proc-dash-tab2-map-download", {})
                    .get("data", {})
                )
                csv_text = dl_data.get("content") if isinstance(dl_data, dict) else None
                filename = (dl_data.get("filename") if isinstance(dl_data, dict) else None) or "Area_Productivity_map.csv"

                if not csv_text or not isinstance(csv_text, str):
                    last_err = f"SOURCE_STRUCTURE_CHANGED: Missing download content in Dash response for {yr}."
                    continue

                raw_bytes = csv_text.encode("utf-8")
                return self._build_success_result(
                    raw_bytes=raw_bytes,
                    filters=filters,
                    method_name="DASHBOARD_DATA_API",
                    content_format="CSV",
                    filename=filename,
                    source_url=UPAG_PORTAL_URL,
                )
            except ValueError as val_err:
                last_err = str(val_err)
                self.logger.warning("UPAg Method 2 dataset validation failed (%s): %s", yr, val_err)
            except Exception as exc:
                err_s = str(exc)
                if "CERTIFICATE_VERIFY_FAILED" in err_s or "SSL" in err_s.upper():
                    return DiscoveryResult(
                        success=False,
                        status="SSL_CERTIFICATE_FAILURE",
                        diagnostics=self.diagnostics,
                        remarks=f"SSL_CERTIFICATE_FAILURE: {exc}",
                    )
                last_err = str(exc)
                self.logger.info("UPAg Method 2 attempt failed (%s): %s", yr, exc)

        return DiscoveryResult(
            success=False,
            status="SOURCE_STRUCTURE_CHANGED" if last_err and "SOURCE_STRUCTURE_CHANGED" in last_err else "ERROR",
            diagnostics=self.diagnostics,
            remarks=last_err or "UPAg dashboard data request failed.",
        )

    @classmethod
    def acquire_from_playwright_page(
        cls,
        page: Any,
        filters: UPAgFilterConfig,
        target_url: Optional[str] = None,
    ) -> Tuple[Optional[bytes], str, Optional[str], Optional[str]]:
        """Locate the UPAg Dash iframe on an open Playwright page, apply filters, click Download Data, and read in memory.

        Returns (raw_bytes, filename, error_status, error_remark).
        """
        temp_dl_path: Optional[str] = None
        try:
            raw_page_url = getattr(page, "url", None)
            current_url = raw_page_url.lower() if isinstance(raw_page_url, str) else ""
            if current_url and "upag.gov.in" not in current_url:
                page.goto(target_url or UPAG_PORTAL_URL, wait_until="domcontentloaded", timeout=45000)

            dash_frame = None
            for _ in range(30):
                dash_frame = next((f for f in page.frames if "dash.upag.gov.in" in (f.url or "")), None)
                if dash_frame:
                    try:
                        if dash_frame.locator("#area-proc-dash-tab2-map-download-button").count() > 0:
                            break
                    except Exception:
                        pass
                page.wait_for_timeout(1000)

            if not dash_frame:
                return (
                    None,
                    "Area_Productivity_map.csv",
                    "SOURCE_STRUCTURE_CHANGED",
                    "SOURCE_STRUCTURE_CHANGED: UPAg dashboard iframe (dash.upag.gov.in) did not load.",
                )

            dash_frame.wait_for_selector("#area-proc-dash-tab2-map-download-button", timeout=25000)
            page.wait_for_timeout(1200)

            if not cls._apply_playwright_filters(page, dash_frame, filters):
                return (
                    None,
                    "Area_Productivity_map.csv",
                    "UNSUPPORTED_FILTER_COMBINATION",
                    f"UNSUPPORTED_FILTER_COMBINATION: Could not select requested UPAg filters ({filters.crop}, {filters.metric}, {filters.season}, {filters.year}).",
                )

            btn = dash_frame.locator("#area-proc-dash-tab2-map-download-button")
            if btn.count() == 0:
                return (
                    None,
                    "Area_Productivity_map.csv",
                    "SOURCE_STRUCTURE_CHANGED",
                    "SOURCE_STRUCTURE_CHANGED: Download Data button missing on UPAg dashboard.",
                )

            with page.expect_download(timeout=30000) as dl_info:
                btn.click()
            dl = dl_info.value
            temp_dl_path = dl.path()
            with open(temp_dl_path, "rb") as fh:
                raw_bytes = fh.read()

            filename = dl.suggested_filename or "Area_Productivity_map.csv"
            return raw_bytes, filename, None, None
        except Exception as exc:
            err_s = str(exc)
            status = "SSL_CERTIFICATE_FAILURE" if "ERR_CERT" in err_s else "BROWSER_REQUIRED"
            return None, "Area_Productivity_map.csv", status, f"UPAg Playwright download failed: {exc}"
        finally:
            if temp_dl_path and os.path.exists(temp_dl_path):
                try:
                    os.remove(temp_dl_path)
                except OSError:
                    pass

    def _try_method_3_playwright_download(self, filters: UPAgFilterConfig) -> Optional[DiscoveryResult]:
        """Method 3: Navigate dashboard in Playwright, set/verify filters, click Download Data, read in memory."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks="Playwright is not installed.",
            )

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        accept_downloads=True,
                        ignore_https_errors=False,
                        viewport={"width": 1440, "height": 900},
                    )
                    page = context.new_page()
                    page.goto(self.target_url or UPAG_PORTAL_URL, wait_until="domcontentloaded", timeout=45000)
                    raw_bytes, filename, err_status, err_remark = self.acquire_from_playwright_page(
                        page, filters=filters, target_url=self.target_url
                    )
                    if err_status or not raw_bytes:
                        return DiscoveryResult(
                            success=False,
                            status=err_status or "BROWSER_REQUIRED",
                            diagnostics=self.diagnostics,
                            remarks=err_remark or "UPAg Playwright download returned no data.",
                        )
                    return self._build_success_result(
                        raw_bytes=raw_bytes,
                        filters=filters,
                        method_name="DASHBOARD_DOWNLOAD_CONTROL",
                        content_format="CSV",
                        filename=filename,
                        source_url=self.target_url or UPAG_PORTAL_URL,
                    )
                finally:
                    browser.close()
        except Exception as exc:
            err_s = str(exc)
            status = "SSL_CERTIFICATE_FAILURE" if "ERR_CERT" in err_s else "BROWSER_REQUIRED"
            return DiscoveryResult(
                success=False,
                status=status,
                diagnostics=self.diagnostics,
                remarks=f"UPAg Playwright download failed: {exc}",
            )

    @staticmethod
    def _select_mantine_option(page: Any, frame: Any, selector: str, target_text: str) -> bool:
        """Select an option from a Dash Mantine Select input if it differs from current value."""
        loc = frame.locator(selector)
        if loc.count() == 0:
            return False
        current = (loc.input_value() or "").strip()
        if current.lower() == target_text.strip().lower():
            return True
        loc.click()
        page.wait_for_timeout(300)
        opt = frame.locator(f".mantine-Select-item:text-is('{target_text}'), [role='option']:text-is('{target_text}')")
        if opt.count() > 0:
            opt.first.click()
            page.wait_for_timeout(1200)
            return True
        page.keyboard.press("Escape")
        return False

    @classmethod
    def _apply_playwright_filters(cls, page: Any, frame: Any, filters: UPAgFilterConfig) -> bool:
        """Apply configured filters in the live UPAg Dash UI. Returns False if a required option is unavailable."""
        if filters.explicit_year:
            if not cls._select_mantine_option(page, frame, "#area-proc-dash-year-slider", filters.year):
                return False
        if not cls._select_mantine_option(page, frame, "#area-proc-dash-crop-select", filters.crop):
            return False
        if not cls._select_mantine_option(page, frame, "#area-proc-dash-season-select", filters.season):
            return False
        if not cls._select_mantine_option(page, frame, "#area-proc-dash-metric-select", filters.metric):
            return False
        if not cls._select_mantine_option(page, frame, "#area-proc-dash-uom-select", filters.uom):
            return False
        return True


__all__ = [
    "UPAG_CROP_ALIASES",
    "UPAgDiscoveryAdapter",
    "UPAgFilterConfig",
    "compute_upag_content_hash",
    "normalize_upag_dataset",
]
