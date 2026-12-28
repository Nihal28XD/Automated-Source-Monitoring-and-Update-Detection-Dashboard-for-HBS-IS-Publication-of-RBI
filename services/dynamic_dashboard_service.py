"""Universal Dynamic SPA & Data Dashboard Acquisition Services.

Provides organization-independent SPA detection, Playwright network-response
collection, public API dataset discovery, schema validation, and deterministic
canonical SHA-256 hashing for dynamic JavaScript dashboards and portals.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from utils.helpers import collapse_whitespace, sanitize_text
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)


class DashboardLifecycleState(str, Enum):
    """Explicit diagnostic lifecycle states for SPA/dashboard acquisition."""

    SPA_DETECTED = "SPA_DETECTED"
    BROWSER_RENDERING = "BROWSER_RENDERING"
    DASHBOARD_LOADING = "DASHBOARD_LOADING"
    NETWORK_CAPTURE_ACTIVE = "NETWORK_CAPTURE_ACTIVE"
    PUBLIC_API_DISCOVERED = "PUBLIC_API_DISCOVERED"
    DATA_EXTRACTION = "DATA_EXTRACTION"
    DATA_VALIDATION = "DATA_VALIDATION"
    HASH_GENERATION = "HASH_GENERATION"
    SAVE_READY = "SAVE_READY"
    COMPLETED = "COMPLETED"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    FAILED = "FAILED"


VOLATILE_KEYS: Set[str] = {
    "timestamp",
    "generated_at",
    "fetched_at",
    "created_at_ms",
    "request_id",
    "session_id",
    "trace_id",
    "correlation_id",
    "cache_buster",
    "etag",
    "expires",
    "nonce",
    "csrf_token",
    "_ts",
    "__t",
}

SENSITIVE_KEY_FRAGMENTS: Tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "authorization",
    "bearer",
    "session_token",
    "access_token",
    "refresh_token",
    "api_key",
    "cookie",
    "set-cookie",
)

IGNORED_API_PATH_HINTS: Tuple[str, ...] = (
    "analytics",
    "gtag",
    "telemetry",
    "beacon",
    "i18n",
    "locale",
    "lang/",
    "translate",
    "favicon",
    "manifest.json",
    "health",
    "ping",
    "metrics",
    "sentry",
    "fonts",
)


@dataclass
class SPADetectionResult:
    is_spa: bool
    signals: List[str] = field(default_factory=list)
    has_hash_route: bool = False
    route_fragment: Optional[str] = None
    frameworks_detected: List[str] = field(default_factory=list)


@dataclass
class CapturedNetworkResponse:
    request_url: str
    http_method: str
    status_code: int
    content_type: str
    response_size: int
    request_params: Dict[str, Any] = field(default_factory=dict)
    response_structure: str = "UNKNOWN"
    initiating_page_url: str = ""
    resource_type: str = ""
    json_payload: Any = None
    text_preview: str = ""
    raw_bytes: Optional[bytes] = None


@dataclass
class ExtractedDashboardDataset:
    endpoint_url: str
    title: str
    records: List[Dict[str, Any]]
    reporting_period: Optional[str] = None
    publication_year: Optional[int] = None
    dimensions: Dict[str, Any] = field(default_factory=dict)
    schema_fields: List[str] = field(default_factory=list)
    record_count: int = 0
    source_kind: str = "PUBLIC_API_JSON"  # PUBLIC_API_JSON | EMBEDDED_JSON
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DashboardValidationResult:
    valid: bool
    error: Optional[str] = None
    record_count: int = 0
    schema_fields: List[str] = field(default_factory=list)


@dataclass
class DashboardAcquisitionResult:
    success: bool
    state: str
    artifact_type: str = "DYNAMIC_DASHBOARD_DATASET"
    dataset: Optional[ExtractedDashboardDataset] = None
    canonical_sha256: Optional[str] = None
    canonical_size_bytes: int = 0
    captured_responses: List[CapturedNetworkResponse] = field(default_factory=list)
    discovered_apis: List[Dict[str, Any]] = field(default_factory=list)
    lifecycle_history: List[str] = field(default_factory=list)
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None


def is_spa_hash_fragment(fragment: Optional[str]) -> bool:
    """Return True when a URL fragment represents a client-side SPA route (e.g., #/ranking)."""
    if not fragment:
        return False
    frag = fragment.strip()
    return frag.startswith("/") or frag.startswith("!/") or "/" in frag


def preserve_spa_url(url: str) -> str:
    """Normalize a URL while preserving SPA hash routes (#/...) and query strings."""
    if not url:
        return url
    try:
        parsed = urlparse(url.strip())
        frag = parsed.fragment if is_spa_hash_fragment(parsed.fragment) else ""
        # Keep query string when present; only normalize empty path to /
        path = parsed.path or "/"
        rebuilt = f"{parsed.scheme}://{parsed.netloc}{path}"
        if parsed.query:
            rebuilt += f"?{parsed.query}"
        if frag:
            rebuilt += f"#{frag}"
        return rebuilt
    except Exception:
        return url


class DynamicDashboardDetector:
    """Detects SPA frameworks, client-side routing, and dynamic dashboard indicators."""

    @staticmethod
    def detect(
        url: str,
        html_text: str = "",
        network_count: int = 0,
        dom_metrics: Optional[Dict[str, Any]] = None,
    ) -> SPADetectionResult:
        signals: List[str] = []
        frameworks: List[str] = []
        parsed = urlparse(url or "")
        has_hash = is_spa_hash_fragment(parsed.fragment)
        if has_hash:
            signals.append(f"hash_route:#{parsed.fragment}")

        html_l = (html_text or "").lower()
        if "<app-root" in html_l or "ng-version" in html_l or "ng-star-inserted" in html_l:
            frameworks.append("Angular")
            signals.append("angular_root")
        if 'id="root"' in html_l or "data-reactroot" in html_l or "__next_data__" in html_l:
            frameworks.append("React")
            signals.append("react_mount")
        if 'id="app"' in html_l or "__nuxt__" in html_l or "data-v-" in html_l:
            frameworks.append("Vue")
            signals.append("vue_mount")
        if "<base href=" in html_l and "<script" in html_l:
            signals.append("spa_base_tag")

        if html_text:
            soup = BeautifulSoup(html_text, "html.parser")
            text_len = len(collapse_whitespace(soup.get_text(" ", strip=True)))
            script_cnt = len(soup.find_all("script"))
            if text_len < 300 and script_cnt >= 2:
                signals.append(f"thin_html_shell(text={text_len},scripts={script_cnt})")

        if dom_metrics:
            if dom_metrics.get("canvas_count", 0) > 0 or dom_metrics.get("svg_chart_count", 0) > 0:
                signals.append("chart_visualizations")
            if dom_metrics.get("table_rows", 0) > 0:
                signals.append("rendered_data_table")

        if network_count > 0:
            signals.append(f"xhr_fetch_activity({network_count})")

        return SPADetectionResult(
            is_spa=bool(signals),
            signals=signals,
            has_hash_route=has_hash,
            route_fragment=parsed.fragment if has_hash else None,
            frameworks_detected=frameworks,
        )


class BrowserNetworkResponseCollector:
    """Collects relevant public Fetch/XHR/JSON/CSV/XLSX/PDF responses from Playwright."""

    def __init__(self, initiating_page_url: str, max_responses: int = 80, max_body_bytes: int = 5 * 1024 * 1024) -> None:
        self.initiating_page_url = initiating_page_url
        self.max_responses = max_responses
        self.max_body_bytes = max_body_bytes
        self.responses: List[CapturedNetworkResponse] = []
        self._seen_keys: Set[Tuple[str, str, int]] = set()

    @staticmethod
    def _has_sensitive_url_params(url: str) -> bool:
        low = url.lower()
        return any(s in low for s in ("password=", "token=", "secret=", "api_key=", "auth="))

    @staticmethod
    def _sanitize_params(url: str) -> Dict[str, Any]:
        try:
            qs = parse_qs(urlparse(url).query)
            cleaned: Dict[str, Any] = {}
            for k, v in qs.items():
                if any(s in k.lower() for s in SENSITIVE_KEY_FRAGMENTS):
                    continue
                cleaned[k] = v[0] if len(v) == 1 else v
            return cleaned
        except Exception:
            return {}

    def on_playwright_response(self, response: Any) -> None:
        """Playwright response listener; retains only safe public data responses."""
        if len(self.responses) >= self.max_responses:
            return
        try:
            req = getattr(response, "request", None)
            resp_url = str(getattr(response, "url", "") or "")
            if not resp_url or not resp_url.startswith(("http://", "https://")):
                return
            is_safe, _ = validate_safe_url(resp_url, resolve_dns=False)
            if not is_safe or self._has_sensitive_url_params(resp_url):
                return

            rt = str(getattr(req, "resource_type", "") or "").lower()
            method = str(getattr(req, "method", "GET") or "GET").upper()
            status = int(getattr(response, "status", 0) or 0)
            headers = getattr(response, "headers", {}) or {}
            ct = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()

            is_relevant = (
                rt in ("xhr", "fetch")
                or "json" in ct
                or "csv" in ct
                or "pdf" in ct
                or "excel" in ct
                or "spreadsheet" in ct
            )
            if not is_relevant or status <= 0 or status >= 400:
                return

            url_low = resp_url.lower()
            if any(hint in url_low for hint in IGNORED_API_PATH_HINTS):
                return

            dedup_key = (method, resp_url, status)
            if dedup_key in self._seen_keys:
                return
            self._seen_keys.add(dedup_key)

            raw_bytes: Optional[bytes] = None
            json_payload: Any = None
            text_preview = ""
            size = 0
            structure = "BINARY"

            try:
                body = response.body()
                if isinstance(body, (bytes, bytearray)):
                    size = len(body)
                    if size <= self.max_body_bytes:
                        raw_bytes = bytes(body)
                        if "json" in ct or (raw_bytes.lstrip()[:1] in (b"{", b"[")):
                            text_preview = raw_bytes[:500].decode("utf-8", errors="replace")
                            try:
                                json_payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                                if isinstance(json_payload, list):
                                    structure = f"JSON_ARRAY[{len(json_payload)}]"
                                elif isinstance(json_payload, dict):
                                    structure = f"JSON_OBJECT[{','.join(list(json_payload.keys())[:6])}]"
                            except Exception:
                                structure = "TEXT"
                        elif "csv" in ct or "text" in ct:
                            structure = "CSV_TEXT" if "csv" in ct else "TEXT"
                            text_preview = raw_bytes[:500].decode("utf-8", errors="replace")
            except Exception:
                pass

            self.responses.append(
                CapturedNetworkResponse(
                    request_url=resp_url,
                    http_method=method,
                    status_code=status,
                    content_type=ct,
                    response_size=size,
                    request_params=self._sanitize_params(resp_url),
                    response_structure=structure,
                    initiating_page_url=self.initiating_page_url,
                    resource_type=rt or "network",
                    json_payload=json_payload,
                    text_preview=text_preview,
                    raw_bytes=raw_bytes if ("pdf" in ct or "csv" in ct or "excel" in ct or "spreadsheet" in ct) else None,
                )
            )
        except Exception as exc:
            logger.debug("BrowserNetworkResponseCollector error: %s", exc)


class PublicApiDiscoveryService:
    """Identifies structured dataset APIs and embedded JSON from captured browser state."""

    @staticmethod
    def extract_embedded_json_datasets(html_text: str, page_url: str) -> List[CapturedNetworkResponse]:
        """Inspect <script type='application/json'> or window.__INITIAL_STATE__ payloads."""
        results: List[CapturedNetworkResponse] = []
        if not html_text:
            return results
        soup = BeautifulSoup(html_text, "html.parser")
        for idx, sc in enumerate(soup.find_all("script")):
            sc_type = (sc.get("type") or "").lower()
            raw = (sc.string or sc.get_text() or "").strip()
            if not raw:
                continue
            payload = None
            if "json" in sc_type:
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = None
            elif any(marker in raw for marker in ("__INITIAL_STATE__", "__NEXT_DATA__", "__NUXT__", "dashboardData", "rankingData")):
                m = re.search(r"=\s*(\{.*\}|\[.*\])\s*;?\s*$", raw, re.DOTALL)
                if m:
                    try:
                        payload = json.loads(m.group(1))
                    except Exception:
                        payload = None
            if isinstance(payload, (list, dict)):
                struct = f"EMBEDDED_ARRAY[{len(payload)}]" if isinstance(payload, list) else f"EMBEDDED_OBJECT[{','.join(list(payload.keys())[:6])}]"
                results.append(
                    CapturedNetworkResponse(
                        request_url=f"{page_url}#embedded-json-{idx+1}",
                        http_method="EMBEDDED",
                        status_code=200,
                        content_type="application/json",
                        response_size=len(raw),
                        response_structure=struct,
                        initiating_page_url=page_url,
                        resource_type="embedded_json",
                        json_payload=payload,
                    )
                )
        return results

    @staticmethod
    def score_dataset_response(resp: CapturedNetworkResponse) -> float:
        """Score how likely a captured JSON response is a substantive dashboard dataset."""
        payload = resp.json_payload
        if payload is None:
            return 0.0
        records = DashboardDataExtractor.unwrap_records(payload)
        if not records:
            return 0.0
        # Filter out pure string lists like ["2025", "2024", ...] unless no richer dataset exists
        dict_records = [r for r in records if isinstance(r, dict)]
        if not dict_records:
            return 0.0
        # Reject link-list publication feeds (those are handled by link extraction)
        sample = dict_records[0]
        keys_l = {str(k).lower() for k in sample.keys()}
        if keys_l & {"document_url", "download_url", "pdf_url"}:
            return 0.1
        # Reward datasets with numeric/metric fields or nested chart/indicator arrays
        metric_signals = 0
        for k, v in sample.items():
            kl = str(k).lower()
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                metric_signals += 1
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                metric_signals += 2
            elif any(tok in kl for tok in ("score", "value", "rank", "index", "area", "state", "district", "indicator", "year", "period")):
                metric_signals += 1
        if metric_signals == 0:
            return 0.0
        size_bonus = min(len(dict_records) / 20.0, 1.0) * 0.3
        return round(min(0.5 + 0.1 * metric_signals + size_bonus, 0.99), 3)


class DashboardDataExtractor:
    """Extracts normalized records, reporting period, and dimensions from dashboard JSON."""

    @staticmethod
    def unwrap_records(payload: Any) -> List[Any]:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("data", "records", "rows", "items", "results", "ranking", "rankings", "series", "chartdata", "values"):
                val = payload.get(key)
                if isinstance(val, list) and val:
                    return val
                if isinstance(val, dict):
                    nested = DashboardDataExtractor.unwrap_records(val)
                    if nested:
                        return nested
            # Fall back to single dict wrapped if it holds metric fields
            if any(isinstance(v, (int, float, list)) for v in payload.values()):
                return [payload]
        return []

    @staticmethod
    def infer_reporting_period(
        endpoint_url: str,
        records: List[Dict[str, Any]],
        dom_text: str = "",
        time_periods_hint: Optional[List[str]] = None,
    ) -> Tuple[Optional[str], Optional[int]]:
        """Infer reporting period and publication year from DOM, API URL, and record fields."""
        # 1. Check explicit FY/range period in rendered DOM (e.g. "2023-24")
        if dom_text:
            fy_matches = re.findall(r"\b(20\d{2}\s*[-–]\s*\d{2,4})\b", dom_text)
            if fy_matches:
                # Normalize whitespace
                period = re.sub(r"\s+", "", fy_matches[0].replace("–", "-"))
                yr = int(period[:4])
                return period, yr

        # 2. Check record fields
        for rec in records[:10]:
            for k in ("reporting_period", "period", "year", "fiscal_year", "time_period", "edition"):
                val = rec.get(k)
                if val is not None and str(val).strip():
                    s_val = str(val).strip()
                    m = re.search(r"(20\d{2})", s_val)
                    if m:
                        return s_val, int(m.group(1))

        # 3. Check API endpoint path / query params (e.g. .../2021 or ?year=2024)
        m_url = re.search(r"(?:^|[/?=_-])(20\d{2}(?:-\d{2,4})?)(?:$|[/?&_])", endpoint_url)
        if m_url:
            p_str = m_url.group(1)
            return p_str, int(p_str[:4])

        # 4. Fallback to time_periods_hint (newest)
        if time_periods_hint:
            years = [int(y) for y in time_periods_hint if re.fullmatch(r"20\d{2}", str(y).strip())]
            if years:
                newest = max(years)
                return str(newest), newest

        return None, None

    @classmethod
    def extract(
        cls,
        resp: CapturedNetworkResponse,
        *,
        title: str,
        dom_text: str = "",
        time_periods_hint: Optional[List[str]] = None,
    ) -> Optional[ExtractedDashboardDataset]:
        raw_records = cls.unwrap_records(resp.json_payload)
        records = [r for r in raw_records if isinstance(r, dict)]
        if not records:
            return None

        schema_fields = sorted({str(k) for rec in records[:25] for k in rec.keys()})
        period, pub_year = cls.infer_reporting_period(
            resp.request_url, records, dom_text=dom_text, time_periods_hint=time_periods_hint
        )

        # Extract representative dimensions (areas, goals/indicators, etc.)
        areas = [str(r.get("area_name") or r.get("state") or r.get("name")) for r in records if (r.get("area_name") or r.get("state") or r.get("name"))]
        dimensions: Dict[str, Any] = {
            "endpoint": resp.request_url,
            "area_count": len(set(areas)) if areas else len(records),
        }
        if areas:
            dimensions["sample_areas"] = areas[:5]
        # Detect nested series/goal dimensions
        for rec in records[:1]:
            for k, v in rec.items():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    sub_names = [str(item.get("name") or item.get("indicator") or item.get("label")) for item in v if isinstance(item, dict) and (item.get("name") or item.get("indicator") or item.get("label"))]
                    if sub_names:
                        dimensions[f"{k}_items"] = sub_names[:20]

        return ExtractedDashboardDataset(
            endpoint_url=resp.request_url,
            title=sanitize_text(title),
            records=records,
            reporting_period=period,
            publication_year=pub_year,
            dimensions=dimensions,
            schema_fields=schema_fields,
            record_count=len(records),
            source_kind="EMBEDDED_JSON" if resp.http_method == "EMBEDDED" else "PUBLIC_API_JSON",
            metadata={
                "http_method": resp.http_method,
                "status_code": resp.status_code,
                "content_type": resp.content_type,
                "response_size": resp.response_size,
                "request_params": resp.request_params,
                "initiating_page_url": resp.initiating_page_url,
            },
        )


class DashboardSchemaValidator:
    """Validates extracted dashboard datasets before canonical hashing."""

    @staticmethod
    def validate(dataset: Optional[ExtractedDashboardDataset]) -> DashboardValidationResult:
        if dataset is None or not dataset.records:
            return DashboardValidationResult(valid=False, error="No structured dashboard records extracted.")
        if not dataset.schema_fields:
            return DashboardValidationResult(valid=False, error="Extracted records have empty schema.")
        # Ensure at least one record has a meaningful metric or nested data structure
        has_substantive_data = False
        for rec in dataset.records[:10]:
            for v in rec.values():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    has_substantive_data = True
                    break
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    has_substantive_data = True
                    break
                if isinstance(v, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", v.strip()):
                    has_substantive_data = True
                    break
            if has_substantive_data:
                break
        if not has_substantive_data:
            return DashboardValidationResult(
                valid=False,
                error="Extracted JSON contains no numeric metrics or structured indicator series.",
                record_count=dataset.record_count,
                schema_fields=dataset.schema_fields,
            )
        return DashboardValidationResult(
            valid=True,
            record_count=dataset.record_count,
            schema_fields=dataset.schema_fields,
        )


class CanonicalDatasetHasher:
    """Deterministic canonicalization and SHA-256 hashing for structured dashboard datasets."""

    @classmethod
    def canonicalize_value(cls, val: Any) -> Any:
        if isinstance(val, dict):
            out: Dict[str, Any] = {}
            for k in sorted(val.keys(), key=lambda x: str(x)):
                k_str = str(k)
                if k_str.lower() in VOLATILE_KEYS:
                    continue
                out[k_str] = cls.canonicalize_value(val[k])
            return out
        if isinstance(val, list):
            norm_items = [cls.canonicalize_value(item) for item in val]
            # Sort deterministically by JSON representation so ordering noise doesn't cause false diffs
            return sorted(norm_items, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
        if isinstance(val, float):
            if val.is_integer():
                return int(val)
            return round(val, 6)
        if isinstance(val, str):
            return collapse_whitespace(val)
        return val

    @classmethod
    def hash_dataset(cls, dataset: ExtractedDashboardDataset) -> Tuple[str, int]:
        """Return (sha256_hex, canonical_byte_size) for a validated dashboard dataset."""
        canonical_payload = {
            "artifact_type": "DYNAMIC_DASHBOARD_DATASET",
            "reporting_period": dataset.reporting_period,
            "records": cls.canonicalize_value(dataset.records),
        }
        canonical_bytes = json.dumps(
            canonical_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical_bytes).hexdigest(), len(canonical_bytes)


class DashboardAcquisitionOrchestrator:
    """Coordinates SPA detection, API dataset discovery, validation, and canonical hashing."""

    @staticmethod
    def evaluate_captured_state(
        *,
        page_url: str,
        target_title: str,
        html_text: str,
        dom_text: str,
        collector: BrowserNetworkResponseCollector,
        dom_metrics: Optional[Dict[str, Any]] = None,
    ) -> DashboardAcquisitionResult:
        lifecycle: List[str] = []
        diags: List[Dict[str, Any]] = []

        spa_info = DynamicDashboardDetector.detect(
            page_url,
            html_text=html_text,
            network_count=len(collector.responses),
            dom_metrics=dom_metrics,
        )
        if spa_info.is_spa:
            lifecycle.append(DashboardLifecycleState.SPA_DETECTED.value)
        lifecycle.append(DashboardLifecycleState.NETWORK_CAPTURE_ACTIVE.value)

        all_responses = list(collector.responses)
        embedded = PublicApiDiscoveryService.extract_embedded_json_datasets(html_text, page_url)
        all_responses.extend(embedded)

        # Look for time-period list endpoints (e.g. ["2025", "2024", ...]) as metadata hint
        time_periods_hint: List[str] = []
        for r in all_responses:
            if isinstance(r.json_payload, list) and r.json_payload and all(isinstance(x, (str, int)) for x in r.json_payload):
                yrs = [str(x).strip() for x in r.json_payload if re.fullmatch(r"20\d{2}", str(x).strip())]
                if yrs:
                    time_periods_hint.extend(yrs)

        scored: List[Tuple[float, CapturedNetworkResponse]] = []
        discovered_apis: List[Dict[str, Any]] = []
        for r in all_responses:
            sc = PublicApiDiscoveryService.score_dataset_response(r)
            if sc > 0:
                scored.append((sc, r))
                discovered_apis.append(
                    {
                        "url": r.request_url,
                        "method": r.http_method,
                        "status_code": r.status_code,
                        "content_type": r.content_type,
                        "response_size": r.response_size,
                        "structure": r.response_structure,
                        "score": sc,
                    }
                )

        if not scored:
            lifecycle.append(DashboardLifecycleState.FAILED.value)
            return DashboardAcquisitionResult(
                success=False,
                state=DashboardLifecycleState.FAILED.value,
                captured_responses=all_responses,
                discovered_apis=discovered_apis,
                lifecycle_history=lifecycle,
                diagnostics=diags,
                error="No public structured dashboard API or embedded dataset detected in captured network responses.",
            )

        lifecycle.append(DashboardLifecycleState.PUBLIC_API_DISCOVERED.value)

        def _url_year_hint(u: str) -> int:
            m = re.search(r"(?:^|[/?=_-])(20\d{2})(?:$|[/?&_-])", u)
            return int(m.group(1)) if m else 0

        scored.sort(key=lambda x: (x[0], _url_year_hint(x[1].request_url), x[1].response_size), reverse=True)

        for _, best_resp in scored[:5]:
            lifecycle.append(DashboardLifecycleState.DATA_EXTRACTION.value)
            dataset = DashboardDataExtractor.extract(
                best_resp,
                title=target_title or "Dynamic Dashboard Dataset",
                dom_text=dom_text,
                time_periods_hint=time_periods_hint,
            )
            lifecycle.append(DashboardLifecycleState.DATA_VALIDATION.value)
            val = DashboardSchemaValidator.validate(dataset)
            if not val.valid or dataset is None:
                diags.append({"endpoint": best_resp.request_url, "validation_error": val.error})
                continue

            lifecycle.append(DashboardLifecycleState.HASH_GENERATION.value)
            sha, size_bytes = CanonicalDatasetHasher.hash_dataset(dataset)
            lifecycle.append(DashboardLifecycleState.SAVE_READY.value)
            lifecycle.append(DashboardLifecycleState.COMPLETED.value)
            return DashboardAcquisitionResult(
                success=True,
                state=DashboardLifecycleState.COMPLETED.value,
                artifact_type="DYNAMIC_DASHBOARD_DATASET",
                dataset=dataset,
                canonical_sha256=sha,
                canonical_size_bytes=size_bytes,
                captured_responses=all_responses,
                discovered_apis=discovered_apis,
                lifecycle_history=lifecycle,
                diagnostics=diags,
            )

        lifecycle.append(DashboardLifecycleState.FAILED.value)
        return DashboardAcquisitionResult(
            success=False,
            state=DashboardLifecycleState.FAILED.value,
            captured_responses=all_responses,
            discovered_apis=discovered_apis,
            lifecycle_history=lifecycle,
            diagnostics=diags,
            error="Discovered JSON endpoints failed dashboard schema validation.",
        )
