"""Comprehensive automated tests for MOSPI discovery adapter and pipeline integration."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import requests

from database.models import AccessMethod, HBSTable, PublicationType, Source
from scrapers.adapters.base_adapter import DiscoveryDiagnostics, DiscoveryResult
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from scrapers.html_scraper import HTMLScraper
from scrapers.pdf_scraper import PDFScraper
from scrapers.publication_listing_scraper import PublicationListingScraper


@pytest.fixture
def mospi_source() -> Source:
    """Fixture providing a mock MOSPI source."""
    return Source(
        id=10,
        source_name="Ministry of Statistics and Programme Implementation",
        source_url="https://mospi.gov.in",
        organization="MOSPI",
        publication_type=PublicationType.PDF,
        access_method=AccessMethod.AUTO,
    )


@pytest.fixture
def mock_categories_response() -> Dict[str, Any]:
    """Mock MOSPI category API response with ASI and EnviStats taxonomy."""
    return {
        "success": True,
        "data": [
            {
                "id": 1,
                "module_name": "publication_reports",
                "categories": [
                    {
                        "id": "cat_011",
                        "category": "Annual Survey of Industries (ASI)",
                        "subcategories": [],
                    },
                    {
                        "id": "cat_015",
                        "category": "EnviStats India",
                        "subcategories": [
                            {"id": "sub_015_001", "name": "Environment Statistics", "is_active": True},
                            {"id": "sub_015_002", "name": "Environment Accounts", "is_active": True},
                        ],
                    },
                    {
                        "id": "cat_002",
                        "category": "National Accounts Statistics",
                        "subcategories": [],
                    },
                ],
            }
        ],
    }


def create_mock_http_response(status_code: int = 200, json_data: Optional[Dict[str, Any]] = None, content: bytes = b"") -> requests.Response:
    """Create a mock HTTP response."""
    resp = requests.Response()
    resp.status_code = status_code
    if json_data is not None:
        raw_bytes = json.dumps(json_data).encode("utf-8")
        resp._content = raw_bytes
        resp.headers["Content-Type"] = "application/json"
    else:
        resp._content = content
        resp.headers["Content-Type"] = "application/pdf"
    return resp


class TestMOSPIDiscoveryAdapter:
    """Unit and functional tests for MOSPIDiscoveryAdapter."""

    def test_can_handle_mospi_urls_and_sources(self, mospi_source: Source) -> None:
        """Verify adapter domain recognition."""
        assert MOSPIDiscoveryAdapter.can_handle("https://mospi.gov.in/publications-reports")
        assert MOSPIDiscoveryAdapter.can_handle("https://www.mospi.gov.in/product/more/6-Data")
        assert MOSPIDiscoveryAdapter.can_handle(mospi_source)

        other_source = Source(id=1, source_name="Reserve Bank of India", source_url="https://rbi.org.in")
        assert not MOSPIDiscoveryAdapter.can_handle(other_source)
        assert not MOSPIDiscoveryAdapter.can_handle("https://rbi.org.in")

    def test_category_and_subcategory_navigation(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify multi-step category resolution using real MOSPI taxonomy."""
        table = HBSTable(
            id=118,
            table_number="118",
            table_name="State-wise Working Capital",
            publication_name="Annual Survey of Industries",
            publication_target="ASI Summary Results",
            publication_section="Annual Survey of Industries (ASI)",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        list_response_cat11 = {
            "status": 200,
            "message": "Retrieved successfully",
            "pagination": {"currentPage": 1, "totalPages": 1, "pageSize": 10, "totalItems": 2},
            "data": [
                {
                    "id": 2725,
                    "title": "<p>ASI Summary Results 2023-24</p>",
                    "published_year": "2025-09-30",
                    "file_one": {
                        "path": "uploads/publications_reports/asi_summary_results_2023_24.pdf",
                        "filename": "ASI Summary Results 2023-24.pdf",
                        "filesize": 5000000,
                    },
                },
                {
                    "id": 785,
                    "title": "ASI Summary Results 2022-23",
                    "published_year": "2024-02-28",
                    "file_one": {
                        "path": "uploads/publications_reports/asi_summary_results_2022_23.pdf",
                        "filename": "ASI Summary Results 2022-23.pdf",
                    },
                },
            ],
        }

        mock_client = MagicMock()
        def mock_post(url: str, data: bytes = b"", headers: Optional[Dict[str, str]] = None) -> requests.Response:
            payload = json.loads(data.decode("utf-8")) if data else {}
            if "fetch-category-subcategory" in url:
                return create_mock_http_response(200, json_data=mock_categories_response)
            elif "get-web-publications-report-list" in url:
                assert payload.get("category_id") == "cat_011"
                return create_mock_http_response(200, json_data=list_response_cat11)
            return create_mock_http_response(404)

        mock_client.post.side_effect = mock_post

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is True
        assert result.status == "SUCCESS"
        assert result.selected_candidate is not None
        assert result.selected_candidate["title"] == "ASI Summary Results 2023-24"
        assert result.document_url == "https://www.mospi.gov.in/uploads/publications_reports/asi_summary_results_2023_24.pdf"

        # Check structured diagnostics
        diag = result.diagnostics
        assert diag.pages_examined == 1
        assert diag.candidates_found == 2
        assert len(diag.requests_attempted) == 2
        assert diag.resolved_document_url == result.document_url
        assert diag.failure_reason is None

    def test_section_not_found_returns_explicit_failure(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify that an unresolvable publication section returns SECTION_NOT_FOUND."""
        table = HBSTable(
            id=999,
            table_number="999",
            table_name="Unknown Table",
            publication_target="Some Target",
            publication_section="NonExistentCategorySectionXYZ",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        mock_client = MagicMock()
        mock_client.post.return_value = create_mock_http_response(200, json_data=mock_categories_response)

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is False
        assert result.status == "SECTION_NOT_FOUND"
        assert "SECTION_NOT_FOUND" in (result.remarks or "")
        assert result.diagnostics.failure_reason == "SECTION_NOT_FOUND"

    def test_pagination_traversal(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify traversal across multiple pages to discover target publication."""
        table = HBSTable(
            id=124,
            table_number="124",
            table_name="State-wise Total Emoluments",
            publication_target="ASI Volume I",
            publication_section="Annual Survey of Industries (ASI)",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        # Page 1 contains other ASI reports, not Volume I
        page1_response = {
            "status": 200,
            "pagination": {"currentPage": 1, "totalPages": 2, "pageSize": 2, "totalItems": 4},
            "data": [
                {
                    "id": 2868,
                    "title": "<p>Factsheet ASI 2024-25</p>",
                    "published_year": "2026-09-30",
                    "file_one": {"path": "uploads/factsheet.pdf"},
                },
                {
                    "id": 2787,
                    "title": "<p>ASI Instruction Manual 2024-25</p>",
                    "published_year": "2026-02-09",
                    "file_one": {"path": "uploads/manual.pdf"},
                },
            ],
        }

        # Page 2 contains Volume I
        page2_response = {
            "status": 200,
            "pagination": {"currentPage": 2, "totalPages": 2, "pageSize": 2, "totalItems": 4},
            "data": [
                {
                    "id": 2726,
                    "title": "<p>ASI 2023-24 Volume I</p>",
                    "published_year": "2025-09-30",
                    "file_one": {"path": "uploads/ASI_Vol_I_2023-24.pdf"},
                },
                {
                    "id": 787,
                    "title": "ASI Volume I 2021-22 Final",
                    "published_year": "2024-02-28",
                    "file_one": {"path": "uploads/ASI_Vol_I_2021-22.pdf"},
                },
            ],
        }

        mock_client = MagicMock()
        def mock_post(url: str, data: bytes = b"", headers: Optional[Dict[str, str]] = None) -> requests.Response:
            payload = json.loads(data.decode("utf-8")) if data else {}
            if "fetch-category-subcategory" in url:
                return create_mock_http_response(200, json_data=mock_categories_response)
            elif "get-web-publications-report-list" in url:
                page_no = payload.get("page_no", 1)
                if page_no == 1:
                    return create_mock_http_response(200, json_data=page1_response)
                elif page_no == 2:
                    return create_mock_http_response(200, json_data=page2_response)
            return create_mock_http_response(404)

        mock_client.post.side_effect = mock_post

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is True
        assert result.status == "SUCCESS"
        assert result.diagnostics.pages_examined == 2
        assert result.selected_candidate is not None
        assert "Volume I" in result.selected_candidate["title"]
        assert result.selected_candidate["title"] == "ASI 2023-24 Volume I"
        assert result.document_url == "https://www.mospi.gov.in/uploads/ASI_Vol_I_2023-24.pdf"

    def test_strict_target_matching_rejects_similar_titles(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify strict matching: Never select a different publication simply because its title is similar."""
        table = HBSTable(
            id=124,
            table_number="124",
            table_name="State-wise Total Emoluments",
            publication_target="ASI Volume I",
            publication_section="Annual Survey of Industries (ASI)",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        # Response only contains "ASI Summary Results" and "Factsheet ASI"
        only_summary_response = {
            "status": 200,
            "pagination": {"currentPage": 1, "totalPages": 1, "pageSize": 10, "totalItems": 2},
            "data": [
                {
                    "id": 2725,
                    "title": "<p>ASI Summary Results 2023-24</p>",
                    "published_year": "2025-09-30",
                    "file_one": {"path": "uploads/asi_summary.pdf"},
                },
                {
                    "id": 2868,
                    "title": "<p>Factsheet ASI 2024-25</p>",
                    "published_year": "2026-09-30",
                    "file_one": {"path": "uploads/factsheet.pdf"},
                },
            ],
        }

        mock_client = MagicMock()
        mock_client.post.side_effect = [
            create_mock_http_response(200, json_data=mock_categories_response),
            create_mock_http_response(200, json_data=only_summary_response),
        ]

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        # Must NOT select "ASI Summary Results" or "Factsheet ASI" when target is "ASI Volume I"
        assert result.success is False
        assert result.status == "TARGET_NOT_FOUND"
        assert result.diagnostics.failure_reason == "TARGET_NOT_FOUND"
        assert result.selected_candidate is None

    def test_browser_required_reported_as_documented_limitation(self, mospi_source: Source) -> None:
        """Verify that unresolvable SPA pages report BROWSER_REQUIRED rather than false success or NO_NEW_DATA."""
        table = HBSTable(
            id=105,
            table_number="105",
            table_name="EnviStats Dashboard",
            publication_target="EnviStats Interactive",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        mock_client = MagicMock()
        # Mock network/API error
        mock_client.post.return_value = create_mock_http_response(500)

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is False
        assert result.status == "BROWSER_REQUIRED"
        assert "BROWSER_REQUIRED" in (result.remarks or "")
        assert result.diagnostics.failure_reason == "BROWSER_REQUIRED"

    def test_empty_results_handling(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify explicit EMPTY_RESULTS status when no items are returned."""
        table = HBSTable(
            id=118,
            table_number="118",
            table_name="State-wise Working Capital",
            publication_section="Annual Survey of Industries (ASI)",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        empty_response = {
            "status": 200,
            "pagination": {"currentPage": 1, "totalPages": 0, "totalItems": 0},
            "data": [],
        }

        mock_client = MagicMock()
        mock_client.post.side_effect = [
            create_mock_http_response(200, json_data=mock_categories_response),
            create_mock_http_response(200, json_data=empty_response),
        ]

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is False
        assert result.status == "EMPTY_RESULTS"
        assert result.diagnostics.failure_reason == "EMPTY_RESULTS"

    def test_product_more_data_endpoint_discovery(self, mospi_source: Source) -> None:
        """Verify discovery on product/more/6-Data (State Domestic Product tables)."""
        table = HBSTable(
            id=26,
            table_number="026",
            table_name="Gross State Value Added (Constant Prices)",
            publication_target="West Bengal",
            publication_section="Data",
            monitoring_endpoint_url="https://mospi.gov.in/product/more/6-Data",
        )

        product_api_response = {
            "status": 200,
            "data": {
                "more_tab_data": {
                    "more_data": [
                        {
                            "id": 1,
                            "category": "State domestic product state series 2004-05",
                            "filename": "West Bengal-GSDP",
                            "file_one": {
                                "path": "https://www.mospi.gov.in/sites/default/files/GSDP_WestBengal.xls",
                                "filename": "GSDP_WestBengal.xls",
                            },
                        },
                        {
                            "id": 2,
                            "category": "State domestic product state series 2004-05",
                            "filename": "Meghalaya-GSDP",
                            "file_one": {
                                "path": "https://www.mospi.gov.in/sites/default/files/GSDP_Meghalaya.xls",
                                "filename": "GSDP_Meghalaya.xls",
                            },
                        },
                    ],
                }
            },
        }

        mock_client = MagicMock()
        mock_client.post.return_value = create_mock_http_response(200, json_data=product_api_response)

        adapter = MOSPIDiscoveryAdapter(mospi_source, hbs_table=table, http_client=mock_client)
        result = adapter.discover()

        assert result.success is True
        assert result.status == "SUCCESS"
        assert result.selected_candidate is not None
        assert "West Bengal" in result.selected_candidate["title"]
        assert result.document_url == "https://www.mospi.gov.in/sites/default/files/GSDP_WestBengal.xls"
        assert result.diagnostics.resolved_document_url == result.document_url


class TestPipelineScraperIntegration:
    """Integration tests verifying HTMLScraper, PDFScraper, and PublicationListingScraper with the adapter."""

    def test_html_scraper_integrates_discovery_adapter(self, mospi_source: Source) -> None:
        """Verify HTMLScraper uses discovery adapter when encountering MOSPI JS shell."""
        table = HBSTable(
            id=26,
            table_number="026",
            table_name="Gross State Value Added (Constant Prices)",
            publication_target="West Bengal",
            publication_section="Data",
            monitoring_endpoint_url="https://mospi.gov.in/product/more/6-Data",
        )

        # MOSPI landing page is a React shell
        spa_shell_html = b'<!DOCTYPE html><html><body><div id="root"></div><script src="/assets/index-b_EjfIwB.js"></script></body></html>'

        product_api_response = {
            "status": 200,
            "data": {
                "more_tab_data": {
                    "more_data": [
                        {
                            "id": 1,
                            "category": "State domestic product state series 2004-05",
                            "filename": "West Bengal-GSDP",
                            "file_one": {
                                "path": "https://www.mospi.gov.in/sites/default/files/GSDP_WestBengal.xls",
                                "filename": "GSDP_WestBengal.xls",
                            },
                        }
                    ],
                }
            },
        }

        mock_client = MagicMock()
        mock_client.post.return_value = create_mock_http_response(200, json_data=product_api_response)

        excel_bytes = b"PK\x03\x04MockExcelData"
        def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 200
            resp._content = excel_bytes
            resp.url = url
            resp.headers["Content-Type"] = "application/vnd.ms-excel"
            resp.elapsed = MagicMock(total_seconds=lambda: 0.15)
            return resp

        scraper = HTMLScraper(mospi_source, hbs_table=table, http_client=mock_client)
        scraper.safe_request = mock_safe_request

        metadata = scraper.extract_metadata(spa_shell_html)

        assert metadata.status == "SUCCESS"
        assert "West Bengal" in (metadata.publication_title or "")
        assert metadata.document_url == "https://www.mospi.gov.in/sites/default/files/GSDP_WestBengal.xls"
        assert metadata.file_hash is not None
        assert metadata.diagnostics is not None
        assert metadata.diagnostics["pages_examined"] == 1
        assert metadata.diagnostics["candidates_found"] == 1

        # Validate that scraper.validate() passes
        assert scraper.validate(metadata) is True

    def test_pdf_scraper_integrates_discovery_adapter(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify PDFScraper uses discovery adapter and downloads discovered document."""
        table = HBSTable(
            id=124,
            table_number="124",
            table_name="State-wise Total Emoluments",
            publication_target="ASI Volume I",
            publication_section="Annual Survey of Industries (ASI)",
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        list_response = {
            "status": 200,
            "pagination": {"currentPage": 1, "totalPages": 1, "pageSize": 10, "totalItems": 1},
            "data": [
                {
                    "id": 2726,
                    "title": "<p>ASI 2023-24 Volume I</p>",
                    "published_year": "2025-09-30",
                    "file_one": {"path": "uploads/ASI_Vol_I_2023-24.pdf"},
                }
            ],
        }

        mock_client = MagicMock()
        def mock_post(url: str, data: bytes = b"", headers: Optional[Dict[str, str]] = None) -> requests.Response:
            if "fetch-category-subcategory" in url:
                return create_mock_http_response(200, json_data=mock_categories_response)
            elif "get-web-publications-report-list" in url:
                return create_mock_http_response(200, json_data=list_response)
            return create_mock_http_response(404)

        mock_client.post.side_effect = mock_post

        raw_pdf_bytes = b"%PDF-1.4 Mock PDF Stream"
        def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 200
            resp._content = raw_pdf_bytes
            resp.url = url
            resp.headers["Content-Type"] = "application/pdf"
            resp.elapsed = MagicMock(total_seconds=lambda: 0.12)
            return resp

        scraper = PDFScraper(mospi_source, hbs_table=table, http_client=mock_client)
        scraper.safe_request = mock_safe_request
        # Landing content is HTML shell
        scraper.landing_content = b'<!DOCTYPE html><html><body><div id="root"></div></body></html>'

        fetched_bytes = scraper.fetch()
        assert fetched_bytes == raw_pdf_bytes

        meta = scraper.extract_metadata(fetched_bytes)
        assert meta.publication_title == "ASI 2023-24 Volume I"
        assert meta.document_url == "https://www.mospi.gov.in/uploads/ASI_Vol_I_2023-24.pdf"
        assert meta.diagnostics is not None
        assert meta.diagnostics["candidates_found"] == 1
        assert meta.file_hash is not None

    def test_publication_listing_scraper_integrates_discovery_adapter(self, mospi_source: Source, mock_categories_response: Dict[str, Any]) -> None:
        """Verify PublicationListingScraper uses discovery adapter for Table 118."""
        table = HBSTable(
            id=118,
            table_number="118",
            table_name="State-wise Working Capital",
            publication_target="ASI Summary Results",
            publication_section="Annual Survey of Industries (ASI)",
            publication_type=PublicationType.PUBLICATION_LISTING,
            monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        )

        list_response = {
            "status": 200,
            "pagination": {"currentPage": 1, "totalPages": 1, "pageSize": 10, "totalItems": 1},
            "data": [
                {
                    "id": 2725,
                    "title": "<p>ASI Summary Results 2023-24</p>",
                    "published_year": "2025-09-30",
                    "file_one": {"path": "uploads/ASI_Summary_Results_2023-24.pdf"},
                }
            ],
        }

        raw_pdf_bytes = b"%PDF-1.5 Mock PDF Document"

        mock_client = MagicMock()
        def mock_post(url: str, data: bytes = b"", headers: Optional[Dict[str, str]] = None) -> requests.Response:
            if "fetch-category-subcategory" in url:
                return create_mock_http_response(200, json_data=mock_categories_response)
            elif "get-web-publications-report-list" in url:
                return create_mock_http_response(200, json_data=list_response)
            return create_mock_http_response(404)

        def mock_get(url: str, **kwargs: Any) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 200
            if "publications-reports" in url:
                resp._content = b'<!DOCTYPE html><html><body><div id="root"></div></body></html>'
                resp.headers["Content-Type"] = "text/html"
            else:
                resp._content = raw_pdf_bytes
                resp.headers["Content-Type"] = "application/pdf"
            resp.url = url
            return resp

        mock_client.post.side_effect = mock_post
        mock_client.get.side_effect = mock_get

        scraper = PublicationListingScraper(mospi_source, hbs_table=table, http_client=mock_client)
        meta = scraper.scrape()

        assert meta.status == "SUCCESS"
        assert meta.publication_title == "ASI Summary Results 2023-24"
        assert meta.document_url == "https://www.mospi.gov.in/uploads/ASI_Summary_Results_2023-24.pdf"
        assert meta.file_hash is not None
        assert meta.diagnostics is not None
        assert meta.diagnostics["selected_candidate"] is not None
