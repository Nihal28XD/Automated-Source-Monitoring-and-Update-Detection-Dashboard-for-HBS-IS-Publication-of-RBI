"""API-based source scraper implementation."""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, Optional
from requests.models import Response

from database.models import Source
from services.metadata_service import MetadataService
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    parse_period_and_years,
    rank_and_select_latest_candidate,
)
from utils.exceptions import ConfigurationError, ScraperError


class APIScraper(BaseScraper):
    """Scraper implementation for JSON REST API sources."""

    def __init__(
        self,
        source: Source,
        metadata_service: Optional[MetadataService] = None,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        **kwargs: object,
    ) -> None:
        super().__init__(source, **kwargs)
        self._metadata_service = metadata_service or MetadataService()
        self._custom_headers = headers or {}
        self._custom_params = params or {}
        self._response: Optional[Response] = None

    def _parse_api_parameters(self) -> Dict[str, Any]:
        """Parse structured API parameters from hbs_table, source, or custom params."""
        import re
        merged_params: Dict[str, Any] = {}

        if self._custom_params:
            merged_params.update(self._custom_params)

        src_params = getattr(self.source, "api_parameters", None)
        tbl_params = getattr(self.hbs_table, "api_parameters", None) if getattr(self, "hbs_table", None) else None

        raw_param_str = tbl_params or src_params
        if raw_param_str and isinstance(raw_param_str, str):
            raw_param_str = raw_param_str.strip()
            if raw_param_str.startswith("{") and raw_param_str.endswith("}"):
                try:
                    parsed_json = json.loads(raw_param_str)
                    if isinstance(parsed_json, dict):
                        for k, v in parsed_json.items():
                            merged_params[str(k).strip()] = str(v).strip()
                except Exception:
                    pass
            else:
                lines = re.split(r"[&\n]+", raw_param_str)
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        merged_params[k.strip()] = v.strip()
                    elif ":" in line:
                        k, v = line.split(":", 1)
                        merged_params[k.strip()] = v.strip()
                    else:
                        merged_params[line] = ""

        return merged_params

    def fetch(self) -> bytes:
        """Fetch raw JSON/text payload from the configured API endpoint."""
        if getattr(self, "landing_content", None) is not None:
            self.logger.debug("Reusing cached API response payload for %s", self.target_url)
            return self.landing_content

        target_url = getattr(self, "target_url", None)
        if not target_url and getattr(self, "hbs_table", None):
            target_url = (
                getattr(self.hbs_table, "official_api_endpoint", None)
                or getattr(self.hbs_table, "api_url", None)
                or getattr(self.hbs_table, "api_endpoint", None)
                or getattr(self.hbs_table, "api_base_url", None)
            )
        elif not target_url and not getattr(self, "hbs_table", None) and getattr(self, "source", None):
            target_url = (
                getattr(self.source, "api_url", None)
                or getattr(self.source, "api_endpoint", None)
                or getattr(self.source, "official_api_endpoint", None)
            )

        if not target_url:
            entity_label = f"Table {getattr(self.hbs_table, 'table_number', 'Unknown')}" if getattr(self, "hbs_table", None) else getattr(self.source, "source_name", "Unknown")
            raise ConfigurationError(f"No explicit API endpoint configured for {entity_label!r}")

        headers = {
            "Accept": "application/json, text/plain, application/xml, */*",
            **self._custom_headers,
        }

        merged_params = self._parse_api_parameters()

        try:
            response = self.safe_request(
                target_url,
                headers=headers,
                params=merged_params if merged_params else None,
            )
            self._response = response
            return response.content
        except ScraperError:
            raise
        except Exception as exc:
            raise ScraperError(f"API request failed for {target_url}: {exc}") from exc

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract metadata from raw API payload."""
        self._downloaded_document_bytes: Optional[bytes] = None
        metadata = PublicationMetadata(source_name=self.source.source_name)

        if self._response is not None:
            metadata.http_status = self._response.status_code
            metadata.etag = self._response.headers.get("ETag")
            metadata.last_modified = self._response.headers.get("Last-Modified")
            metadata.response_time_ms = int(
                self._response.elapsed.total_seconds() * 1000
            )
            metadata.publication_url = self._response.url

        if self._response is not None and getattr(self._response, "status_code", None) == 304:
            prev = getattr(self, "previous_metadata", None)
            if prev:
                metadata.publication_title = prev.publication_title
                metadata.publication_period = prev.publication_period
                metadata.publication_year = prev.publication_year
                metadata.reporting_year = prev.reporting_year
                metadata.publication_date = prev.publication_date
                metadata.version = prev.version
                metadata.edition = prev.edition
                metadata.volume = prev.volume
                metadata.file_name = prev.file_name
                metadata.content_type = prev.content_type
                metadata.file_size = prev.file_size
                metadata.file_hash = prev.file_hash
                metadata.document_url = prev.document_url
                metadata.selected_variant = prev.selected_variant
                metadata.publication_variant = prev.publication_variant
                metadata.resource_id = prev.resource_id
                metadata.etag = self._response.headers.get("ETag") or prev.etag
                metadata.last_modified = self._response.headers.get("Last-Modified") or prev.last_modified
            metadata.remarks = "HTTP 304 Not Modified: Document unchanged."
            return metadata

        metadata.file_hash = None
        metadata.publication_title = None

        target_url = metadata.publication_url or getattr(self, "target_url", None) or (getattr(self.hbs_table, "official_api_endpoint", None) if getattr(self, "hbs_table", None) else None) or ""

        try:
            payload = json.loads(raw_content.decode("utf-8"))
            candidate_items: list[dict[str, Any]] = []

            # 1. Log raw API result summary (without credentials or secrets)
            top_level_keys = list(payload.keys()) if isinstance(payload, dict) else [f"list[{len(payload)}]"]
            self.logger.info(
                "API Response Summary: HTTP Status=%s | Content-Type=%s | Top-Level Keys=%s",
                metadata.http_status,
                self._response.headers.get("Content-Type") if self._response else "application/json",
                top_level_keys,
            )

            # Direct base64 document payload detection (e.g. UDISE+ API returning {"pdf": "JVBERi..."})
            direct_b64_bytes: Optional[bytes] = None
            if isinstance(payload, dict):
                for b64_key in ("pdf", "data", "file", "document", "content", "payload"):
                    if b64_key in payload and isinstance(payload[b64_key], str):
                        b64_val = payload[b64_key].strip()
                        if b64_val.startswith("JVBERi") or "base64" in b64_val or len(b64_val) > 200:
                            if "," in b64_val and "base64" in b64_val[:50]:
                                b64_val = b64_val.split(",", 1)[1]
                            try:
                                decoded = base64.b64decode(b64_val)
                                if decoded.startswith(b"%PDF") or len(decoded) > 100:
                                    direct_b64_bytes = decoded
                                    break
                            except Exception:
                                pass

            if direct_b64_bytes:
                fname = self._metadata_service.extract_filename(target_url) or "document.pdf"
                cand_title = (
                    payload.get("title")
                    or payload.get("publication_title")
                    or payload.get("name")
                    or getattr(self.hbs_table, "publication_target", None)
                    or getattr(self.hbs_table, "publication_name", None)
                    or fname.replace("_", " ").replace("-", " ")
                )
                cand_period, sy, ey = parse_period_and_years(str(cand_title or ""), str(target_url or ""))
                candidate_items.append({
                    "title": str(cand_title).strip(),
                    "display_text": str(cand_title).strip(),
                    "candidate_display_text": str(cand_title).strip(),
                    "variant": getattr(self.hbs_table, "publication_variant", None) or ("NEP" if "nep" in str(target_url).lower() else None),
                    "url": target_url,
                    "document_url": target_url,
                    "file_name": fname,
                    "extension": "pdf" if direct_b64_bytes.startswith(b"%PDF") else "bin",
                    "resource_id": payload.get("id") or payload.get("resource_id"),
                    "resources": [],
                    "resource_count": 1,
                    "date": None,
                    "year": ey,
                    "period": cand_period,
                    "start_year": sy,
                    "end_year": ey,
                    "raw_bytes": direct_b64_bytes,
                    "order_index": 0,
                    "discovery_method": "API",
                })
                metadata.candidates_found = 1
                raw_list = []
            elif isinstance(payload, list):
                raw_list = payload
            elif isinstance(payload, dict):
                raw_list = None
                for container_key in ("data", "records", "results", "items", "rows", "catalog", "publications", "entries"):
                    if container_key in payload and isinstance(payload[container_key], list):
                        raw_list = payload[container_key]
                        break
                if raw_list is None:
                    for parent_k in ("result", "response", "data", "catalog"):
                        if parent_k in payload and isinstance(payload[parent_k], dict):
                            for sub_k in ("rows", "records", "items", "results", "data", "publications", "entries"):
                                if sub_k in payload[parent_k] and isinstance(payload[parent_k][sub_k], list):
                                    raw_list = payload[parent_k][sub_k]
                                    break
                            if raw_list is not None:
                                break
                if raw_list is None:
                    raw_list = [payload]
            else:
                raw_list = []

            if not direct_b64_bytes:
                metadata.candidates_found = len(raw_list)

                # Log first 3 candidate titles & candidate IDs
                first_3_summary = [
                    f"Title={r.get('title') or r.get('name')!r}, ID={r.get('id') or r.get('idno')!r}"
                    for r in raw_list[:3] if isinstance(r, dict)
                ]
                self.logger.info("API Records Found: count=%d | Sample: %s", len(raw_list), first_3_summary)

            # 3. Parse each record into PublicationCandidate dictionary
            for idx, raw_elem in enumerate(raw_list):
                if isinstance(raw_elem, dict):
                    t = (
                        raw_elem.get("title")
                        or raw_elem.get("publication_title")
                        or raw_elem.get("publication_name")
                        or raw_elem.get("name")
                    )
                    catalog_url = (
                        raw_elem.get("url")
                        or raw_elem.get("publication_url")
                        or raw_elem.get("link")
                        or target_url
                    )

                    # Extract resources (e.g. NADA resources list)
                    raw_resources = (
                        raw_elem.get("resources")
                        or raw_elem.get("resource")
                        or raw_elem.get("files")
                        or raw_elem.get("downloads")
                        or []
                    )
                    if isinstance(raw_resources, dict):
                        raw_resources = [raw_resources]

                    extracted_resources: list[dict[str, Any]] = []
                    best_doc_url: Optional[str] = None
                    best_ext: Optional[str] = None
                    best_fname: Optional[str] = None
                    best_res_id: Optional[str] = None

                    for r_item in raw_resources:
                        if isinstance(r_item, dict):
                            r_link = (
                                r_item.get("link")
                                or r_item.get("url")
                                or r_item.get("download_url")
                                or r_item.get("file_url")
                            )
                            r_ext = str(r_item.get("ext") or r_item.get("extension") or "").lower().lstrip(".")
                            r_title = r_item.get("title") or r_item.get("file_name") or r_item.get("name")
                            r_id = r_item.get("resource_id") or r_item.get("id")

                            if r_link:
                                if not r_ext and "." in r_link.split("?")[0]:
                                    r_ext = r_link.split("?")[0].split(".")[-1].lower()
                                extracted_resources.append({
                                    "resource_id": str(r_id) if r_id else None,
                                    "url": r_link,
                                    "ext": r_ext,
                                    "title": r_title,
                                })
                                # Prefer PDF if multiple resources exist
                                if best_doc_url is None or r_ext == "pdf":
                                    best_doc_url = r_link
                                    best_ext = r_ext
                                    best_fname = r_title
                                    best_res_id = str(r_id) if r_id else None

                    # If no resource object, check direct download fields on record
                    if not best_doc_url:
                        direct_dl = (
                            raw_elem.get("download_url")
                            or raw_elem.get("file_url")
                            or raw_elem.get("document_url")
                        )
                        if direct_dl:
                            best_doc_url = direct_dl
                            if "." in direct_dl.split("?")[0]:
                                best_ext = direct_dl.split("?")[0].split(".")[-1].lower()
                            best_fname = self._metadata_service.extract_filename(direct_dl)

                    d_val = (
                        raw_elem.get("publication_date")
                        or raw_elem.get("published_date")
                        or raw_elem.get("updated_at")
                        or raw_elem.get("date")
                        or raw_elem.get("release_date")
                    )
                    d_parsed = self._metadata_service.normalize_date(str(d_val)) if d_val else None
                    y_val = raw_elem.get("year") or raw_elem.get("publication_year")
                    period, sy, ey = parse_period_and_years(str(t or ""), str(best_doc_url or catalog_url or ""))

                    if t:
                        if len(extracted_resources) > 1:
                            for r_idx, r_item in enumerate(extracted_resources):
                                r_title = r_item.get("title") or ""
                                cand_title = f"{str(t).strip()} - {r_title}" if r_title and r_title.lower() not in str(t).lower() else str(t).strip()
                                candidate_items.append({
                                    "title": cand_title,
                                    "display_text": r_title or str(t).strip(),
                                    "candidate_display_text": f"{str(t).strip()} {r_title}".strip(),
                                    "variant": r_title or None,
                                    "url": str(catalog_url).strip() if catalog_url else target_url,
                                    "document_url": r_item.get("url"),
                                    "file_name": r_item.get("title") or best_fname,
                                    "extension": r_item.get("ext"),
                                    "resource_id": r_item.get("resource_id"),
                                    "resources": extracted_resources,
                                    "resource_count": len(extracted_resources),
                                    "idno": raw_elem.get("idno"),
                                    "id": raw_elem.get("id"),
                                    "date": d_parsed,
                                    "year": int(y_val) if y_val and str(y_val).isdigit() else ey,
                                    "period": period,
                                    "start_year": sy,
                                    "end_year": ey,
                                    "order_index": idx * 100 + r_idx,
                                })
                        else:
                            candidate_items.append({
                                "title": str(t).strip(),
                                "display_text": str(t).strip(),
                                "candidate_display_text": str(t).strip(),
                                "variant": None,
                                "url": str(catalog_url).strip() if catalog_url else target_url,
                                "document_url": best_doc_url,
                                "file_name": best_fname,
                                "extension": best_ext,
                                "resource_id": best_res_id,
                                "resources": extracted_resources,
                                "resource_count": len(extracted_resources),
                                "idno": raw_elem.get("idno"),
                                "id": raw_elem.get("id"),
                                "date": d_parsed,
                                "year": int(y_val) if y_val and str(y_val).isdigit() else ey,
                                "period": period,
                                "start_year": sy,
                                "end_year": ey,
                                "order_index": idx,
                            })

            tbl_name = getattr(self.hbs_table, "table_name", None) if getattr(self, "hbs_table", None) else None
            pub_name = getattr(self.hbs_table, "publication_name", None) if getattr(self, "hbs_table", None) else self.source.publication_name
            pub_target = getattr(self.hbs_table, "publication_target", None) if getattr(self, "hbs_table", None) else None
            pub_section = getattr(self.hbs_table, "publication_section", None) if getattr(self, "hbs_table", None) else None
            pub_variant = getattr(self.hbs_table, "publication_variant", None) if getattr(self, "hbs_table", None) else None
            pub_keywords = getattr(self.hbs_table, "publication_keywords", None) if getattr(self, "hbs_table", None) else None
            pub_exclude_keywords = getattr(self.hbs_table, "publication_exclude_keywords", None) if getattr(self, "hbs_table", None) else None
            org_name = getattr(self.source, "organization", None)

            metadata.publication_target = pub_target
            metadata.publication_section = pub_section
            metadata.publication_variant = pub_variant
            metadata.required_variant = pub_variant

            accepted_candidates, rejected_candidates = filter_and_validate_candidates(
                candidate_items,
                table_name=tbl_name,
                publication_name=pub_name,
                publication_target=pub_target,
                publication_section=pub_section,
                publication_keywords=pub_keywords,
                publication_exclude_keywords=pub_exclude_keywords,
                organization=org_name,
                endpoint_url=target_url,
                source_url=self.source.source_url,
            )

            metadata.accepted_candidates = accepted_candidates
            metadata.rejected_candidates = rejected_candidates

            if accepted_candidates:
                selected = rank_and_select_latest_candidate(
                    accepted_candidates,
                    table_name=tbl_name,
                    publication_name=pub_name,
                    publication_target=pub_target,
                    publication_section=pub_section,
                    publication_variant=pub_variant,
                    publication_keywords=pub_keywords,
                    publication_exclude_keywords=pub_exclude_keywords,
                    organization=org_name,
                    endpoint_url=target_url,
                    source_url=self.source.source_url,
                )

                if selected:
                    metadata.publication_title = selected["title"]
                    metadata.publication_url = selected["url"]
                    metadata.document_url = selected.get("document_url") or selected["url"]
                    metadata.file_name = selected.get("file_name")
                    metadata.resource_id = selected.get("resource_id")
                    metadata.publication_date = selected.get("date")
                    metadata.publication_period = selected.get("period")
                    metadata.publication_year = selected.get("end_year") or selected.get("year")
                    metadata.reporting_year = metadata.publication_year
                    metadata.version = selected.get("version")

                    metadata.selected_variant = selected.get("variant")

                    if selected.get("raw_bytes"):
                        raw_doc_bytes = selected["raw_bytes"]
                        self._downloaded_document_bytes = raw_doc_bytes
                        metadata.file_hash = self.calculate_hash(raw_doc_bytes)
                        metadata.file_size = len(raw_doc_bytes)
                        metadata.content_type = "application/pdf" if raw_doc_bytes.startswith(b"%PDF") else "application/octet-stream"
                        metadata.http_status = metadata.http_status or 200
                    else:
                        selected_doc_url = selected.get("document_url") or selected.get("url", "")
                        if selected_doc_url and selected_doc_url != target_url and (
                            any(selected_doc_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip"])
                            or "download" in selected_doc_url.lower()
                        ):
                            try:
                                doc_resp = self.safe_request(selected_doc_url)
                                if doc_resp and doc_resp.content:
                                    content_bytes = doc_resp.content
                                    content_type = doc_resp.headers.get("Content-Type", "application/pdf")

                                    # Check if doc_resp returned JSON wrapping a base64 document
                                    if content_bytes.startswith(b"{") or "json" in content_type.lower():
                                        try:
                                            doc_json = json.loads(content_bytes.decode("utf-8"))
                                            if isinstance(doc_json, dict):
                                                for b64_k in ("pdf", "data", "file", "document", "content"):
                                                    if b64_k in doc_json and isinstance(doc_json[b64_k], str):
                                                        b64_val = doc_json[b64_k].strip()
                                                        if b64_val.startswith("JVBERi") or "base64" in b64_val or len(b64_val) > 200:
                                                            if "," in b64_val and "base64" in b64_val[:50]:
                                                                b64_val = b64_val.split(",", 1)[1]
                                                            decoded = base64.b64decode(b64_val)
                                                            if decoded.startswith(b"%PDF") or len(decoded) > 100:
                                                                content_bytes = decoded
                                                                content_type = "application/pdf"
                                                                break
                                        except Exception:
                                            pass

                                    self._downloaded_document_bytes = content_bytes
                                    metadata.file_hash = self.calculate_hash(content_bytes)
                                    metadata.document_url = doc_resp.url
                                    metadata.content_type = content_type
                                    metadata.file_size = len(content_bytes)
                                    metadata.http_status = doc_resp.status_code
                                    metadata.etag = doc_resp.headers.get("ETag") or metadata.etag
                                    metadata.last_modified = doc_resp.headers.get("Last-Modified") or metadata.last_modified
                                    metadata.file_name = (
                                        self._metadata_service.extract_filename(doc_resp.url)
                                        or selected.get("file_name")
                                    )
                                else:
                                    metadata.publication_title = None
                                    metadata.file_hash = None
                                    metadata.remarks = f"Document resource at {selected_doc_url} returned empty content."
                            except Exception as doc_exc:
                                self.logger.debug("Could not download API document URL %s: %s", selected_doc_url, doc_exc)
                                metadata.publication_title = None
                                metadata.file_hash = None
                                metadata.remarks = f"Document download failed for resource {selected_doc_url}: {doc_exc}"
                        else:
                            selected_bytes = json.dumps(selected, sort_keys=True, default=str).encode("utf-8")
                            metadata.file_hash = self.calculate_hash(selected_bytes)
                            metadata.content_type = "application/json"
                            metadata.file_size = len(selected_bytes)
                else:
                    metadata.publication_title = None
                    metadata.file_hash = None
                    rejection_summary = "; ".join(r.get("reason", "Filtered out") for r in rejected_candidates[:3]) if rejected_candidates else "No matching candidate."
                    if pub_variant:
                        metadata.remarks = f"VARIANT_NOT_FOUND: Configured publication_variant '{pub_variant}' not found for latest edition."
                    else:
                        metadata.remarks = f"No relevant publication candidate found in API response. ({rejection_summary})"
            else:
                metadata.publication_title = None
                metadata.file_hash = None
                rejection_summary = "; ".join(r.get("reason", "Filtered out") for r in rejected_candidates[:3]) if rejected_candidates else "No candidates in response."
                metadata.remarks = f"No relevant publication candidate found in API response. ({rejection_summary})"

        except Exception as exc:
            self.logger.debug(
                "Could not parse JSON payload for API source %s: %s",
                self.source.source_name,
                exc,
            )
            metadata.publication_title = None
            metadata.file_hash = None
            metadata.remarks = f"Malformed API JSON response: {exc}"

        if metadata.publication_year is None and metadata.publication_title:
            metadata.publication_year = self._metadata_service.extract_year(
                publication_title=metadata.publication_title,
                publication_date=metadata.publication_date,
            )

        return metadata

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate extracted API metadata."""
        if metadata.http_status == 304:
            return True
        return bool(metadata.publication_title and metadata.file_hash)


__all__ = ["APIScraper"]
