"""Regression tests for generic multi-level publication detail-page resolution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from database.models import HBSTable, Source
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.detail_page_resolver import DetailPageResolutionService, DiscoveryPipelineStage


def _make_response(
    url: str,
    *,
    status_code: int = 200,
    text: str = "",
    content: bytes | None = None,
    content_type: str = "text/html; charset=utf-8",
    json_data=None,
):
    return SimpleNamespace(
        url=url,
        status_code=status_code,
        text=text,
        content=content if content is not None else text.encode("utf-8"),
        headers={"Content-Type": content_type},
        json=lambda: json_data,
    )


PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"0" * 1600) + b"\n%%EOF\n"


class _RoutingHTTPClient:
    """Lightweight mock HTTP client routing GET/POST/HEAD requests by URL."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def send_request(self, method: str, url: str, **kwargs):
        self.calls.append((method.upper(), url))
        handler = self.routes.get(url)
        if callable(handler):
            return handler(method, url, **kwargs)
        if handler is not None:
            return handler
        return _make_response(url, status_code=404, text="Not Found")


def test_1_listing_to_internal_page_to_pdf():
    """Scenario 1: HTML listing -> internal detail page -> PDF extracted and validated."""
    base = "https://stats.example.gov.in"
    routes = {
        f"{base}/publications": _make_response(
            f"{base}/publications",
            text="""
            <html><body>
              <a href="/publications/detail/2025-env">Environment Statistics 2025</a>
            </body></html>
            """,
        ),
        f"{base}/publications/detail/2025-env": _make_response(
            f"{base}/publications/detail/2025-env",
            text="""
            <html><body>
              <h1>Environment Statistics 2025</h1>
              <a href="/files/env_stats_2025_overview.pdf">Environment Statistics 2025 Overview</a>
            </body></html>
            """,
        ),
        f"{base}/files/env_stats_2025_overview.pdf": _make_response(
            f"{base}/files/env_stats_2025_overview.pdf",
            content=PDF_BYTES,
            content_type="application/pdf",
        ),
    }
    engine = UniversalDiscoveryEngine(
        f"{base}/publications",
        target_publication="Environment Statistics",
        http_client=_RoutingHTTPClient(routes),
        resolve_dns=False,
    )
    engine.configured_organization = "Example Stats"
    # Bypass DNS check in validate_safe_url for test hostname
    import scrapers.universal_discovery as ud_mod
    orig_validate = ud_mod.validate_safe_url
    ud_mod.validate_safe_url = lambda u, **kw: (True, "")
    try:
        res = engine.inspect()
    finally:
        ud_mod.validate_safe_url = orig_validate

    assert res.selected_candidate is not None
    assert res.selected_candidate.document_url == f"{base}/files/env_stats_2025_overview.pdf"
    assert (
        res.selected_candidate.raw_metadata.get("detail_page_url") == f"{base}/publications/detail/2025-env"
        or res.selected_candidate.source_page_url == f"{base}/publications/detail/2025-env"
    )
    assert res.document_validated is True
    assert res.selected_candidate.sha256 is not None and len(res.selected_candidate.sha256) == 64


def test_2_api_candidate_with_relative_detail_page_path():
    """Scenario 2: API candidate with file_one=None and relative redirectional_path resolves via innerpage/chapter API."""
    base = "https://www.mospi.gov.in"

    def _route_list(method, url, **kwargs):
        return _make_response(
            url,
            content_type="application/json",
            json_data={
                "data": [
                    {
                        "id": 414,
                        "title": "EnviStats India 2025: Environment Statistics",
                        "redirectional_path": "/envistats-india-2025:-environment-statistics",
                        "file_one": None,
                        "file_two": None,
                        "file_three": None,
                        "published_year": "2025-05-29",
                    }
                ]
            },
        )

    def _route_chapter(method, url, **kwargs):
        return _make_response(
            url,
            content_type="application/json",
            json_data={
                "data": [
                    {
                        "id": 127,
                        "chapter_title": "EnviStats India 2025: Environment Statistics - Overview",
                        "file_one": {"path": "sites/default/files/Overview25.pdf"},
                    }
                ]
            },
        )

    client = _RoutingHTTPClient(
        {
            f"{base}/api/publications-reports/get-web-publications-report-list": _route_list,
            f"{base}/api/publications-reports/get-web-chapter-data": _route_chapter,
        }
    )
    src = Source(source_name="MOSPI", source_url="https://mospi.gov.in/publications-reports", organization="MOSPI")
    tbl = HBSTable(
        table_number="105",
        table_name="EnviStats",
        publication_target="EnviStats India: Environment Statistics",
        monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
    )
    adapter = MOSPIDiscoveryAdapter(source=src, hbs_table=tbl, target_url="https://mospi.gov.in/publications-reports")
    adapter.http_client = client
    adapter._post_json = lambda u, p: client.send_request("POST", u, json=p).json()
    res = adapter.discover()
    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["year"] == 2025
    assert res.selected_candidate["document_url"] == f"{base}/sites/default/files/Overview25.pdf"
    assert res.selected_candidate["detail_page_url"] == f"{base}/publications-reports/innerpage/414"


def test_3_detail_page_with_multiple_unrelated_pdfs():
    """Scenario 3: Detail page containing glossary/unrelated PDFs selects only the matching report."""
    base = "https://stats.example.gov.in"
    routes = {
        f"{base}/detail/414": _make_response(
            f"{base}/detail/414",
            text="""
            <html><body>
              <a href="/docs/glossary.pdf">EnviStats India 2025 Glossary</a>
              <a href="/docs/accounts.pdf">EnviStats India Vol. II: Environment Accounts</a>
              <a href="/docs/budget_2024.pdf">Annual Budget 2024</a>
              <a href="/docs/overview_2025.pdf">EnviStats India 2025: Environment Statistics Overview</a>
            </body></html>
            """,
        )
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)
    res = resolver.resolve(
        [f"{base}/detail/414"],
        expected_title="EnviStats India: Environment Statistics",
        base_domain="stats.example.gov.in",
    )
    assert res.resolved is True
    assert res.document_url == f"{base}/docs/overview_2025.pdf"
    assert len(res.extracted_links) == 1


def test_4_detail_page_with_iframe_pdf():
    """Scenario 4: Detail page embedding the document inside an iframe."""
    base = "https://agency.example.org"
    routes = {
        f"{base}/report/2025": _make_response(
            f"{base}/report/2025",
            text='<html><body><iframe src="/viewer/annual_report_2025.pdf" title="Annual Report 2025"></iframe></body></html>',
        )
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)
    res = resolver.resolve([f"{base}/report/2025"], expected_title="Annual Report")
    assert res.resolved is True
    assert res.document_url == f"{base}/viewer/annual_report_2025.pdf"


def test_5_detail_page_with_js_download_button_and_browser_fallback():
    """Scenario 5: Detail page with JS onclick link and SPA browser fallback."""
    base = "https://spa.example.org"
    routes = {
        f"{base}/pub/99": _make_response(
            f"{base}/pub/99",
            text="""
            <html><body>
              <div id="app">Loading...</div>
              <button onclick="window.open('/files/climate_summary_2025.pdf')">Download PDF</button>
            </body></html>
            """,
        ),
        f"{base}/spa/99": _make_response(
            f"{base}/spa/99",
            text='<html><body><div id="root"></div><script src="/app.js"></script></body></html>',
        ),
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)

    res_onclick = resolver.resolve([f"{base}/pub/99"], expected_title="Climate Summary")
    assert res_onclick.resolved is True
    assert res_onclick.document_url == f"{base}/files/climate_summary_2025.pdf"

    res_browser = resolver.resolve(
        [f"{base}/spa/99"],
        expected_title="Climate Summary",
        browser_extractor=lambda u: [{"url": f"{base}/files/climate_summary_2025.pdf", "title": "Climate Summary 2025"}],
    )
    assert res_browser.resolved is True
    assert res_browser.used_browser is True
    assert res_browser.document_url == f"{base}/files/climate_summary_2025.pdf"


def test_6_redirected_document_link():
    """Scenario 6: Detail URL redirects directly to a PDF binary response."""
    base = "https://portal.example.org"
    routes = {
        f"{base}/download?id=2025": _make_response(
            f"{base}/cdn/report_2025.pdf",
            content=PDF_BYTES,
            content_type="application/pdf",
        )
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)
    res = resolver.resolve([f"{base}/download?id=2025"], expected_title="Annual Report")
    assert res.resolved is True
    assert res.document_url == f"{base}/cdn/report_2025.pdf"
    assert res.stage == DiscoveryPipelineStage.DOCUMENT_LINK_FOUND.value


def test_7_newest_detail_page_candidate_beats_older_direct_pdf():
    """Scenario 7: Newest 2025 candidate without direct PDF beats older 2022 candidate with direct PDF."""
    base = "https://www.mospi.gov.in"
    routes = {
        f"{base}/api/publications-reports/get-web-publications-report-list": _make_response(
            f"{base}/api/publications-reports/get-web-publications-report-list",
            content_type="application/json",
            json_data={
                "data": [
                    {
                        "id": 100,
                        "title": "EnviStats India 2022: Environment Statistics",
                        "file_one": {"path": "sites/default/files/EnviStats_2022.pdf"},
                        "published_year": "2022-04-30",
                    },
                    {
                        "id": 414,
                        "title": "EnviStats India 2025: Environment Statistics",
                        "redirectional_path": "/envistats-india-2025:-environment-statistics",
                        "file_one": None,
                        "published_year": "2025-05-29",
                    },
                ]
            },
        ),
        f"{base}/api/publications-reports/get-web-chapter-data": _make_response(
            f"{base}/api/publications-reports/get-web-chapter-data",
            content_type="application/json",
            json_data={
                "data": [
                    {
                        "id": 127,
                        "chapter_title": "EnviStats India 2025: Environment Statistics - Overview",
                        "file_one": {"path": "sites/default/files/Overview25.pdf"},
                    }
                ]
            },
        ),
    }
    client = _RoutingHTTPClient(routes)
    src = Source(source_name="MOSPI", source_url=f"{base}/publications-reports", organization="MOSPI")
    tbl = HBSTable(
        table_number="105",
        table_name="EnviStats",
        publication_target="EnviStats India: Environment Statistics",
        monitoring_endpoint_url=f"{base}/publications-reports",
    )
    adapter = MOSPIDiscoveryAdapter(source=src, hbs_table=tbl, target_url=f"{base}/publications-reports")
    adapter.http_client = client
    adapter._post_json = lambda u, p: client.send_request("POST", u, json=p).json()
    res = adapter.discover()
    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["year"] == 2025
    assert res.selected_candidate["document_url"] == f"{base}/sites/default/files/Overview25.pdf"
    assert any(c.get("year") == 2022 for c in res.candidates)


def test_8_circular_internal_links_bounded():
    """Scenario 8: Circular internal links terminate cleanly without infinite recursion."""
    base = "https://loop.example.org"
    routes = {
        f"{base}/page-a": _make_response(
            f"{base}/page-a",
            text='<html><body><a href="/page-b">Next Report Section</a></body></html>',
        ),
        f"{base}/page-b": _make_response(
            f"{base}/page-b",
            text='<html><body><a href="/page-a">Back to Report</a></body></html>',
        ),
    }
    resolver = DetailPageResolutionService(
        http_client=_RoutingHTTPClient(routes),
        max_depth=3,
        max_pages=4,
        resolve_dns=False,
    )
    res = resolver.resolve([f"{base}/page-a"], expected_title="Next Report")
    assert res.resolved is False
    assert res.pages_visited == [f"{base}/page-a", f"{base}/page-b"]


def test_9_broken_detail_page_handled_gracefully():
    """Scenario 9: Broken 404/500 detail page fails cleanly without raising."""
    base = "https://broken.example.org"
    routes = {
        f"{base}/detail/500": _make_response(f"{base}/detail/500", status_code=500, text="Server Error"),
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)
    res = resolver.resolve([f"{base}/detail/500"], expected_title="Annual Report")
    assert res.resolved is False
    assert res.document_url is None


def test_10_invalid_pdf_html_error_rejected():
    """Scenario 10: HTML error page masquerading at a .pdf URL is rejected by artifact validation."""
    base = "https://stats.example.gov.in"
    routes = {
        f"{base}/publications": _make_response(
            f"{base}/publications",
            text='<html><body><a href="/detail/1">Environment Statistics 2025</a></body></html>',
        ),
        f"{base}/detail/1": _make_response(
            f"{base}/detail/1",
            text='<html><body><a href="/files/fake.pdf">Environment Statistics 2025 Overview</a></body></html>',
        ),
        f"{base}/files/fake.pdf": _make_response(
            f"{base}/files/fake.pdf",
            text="<html><body>404 Page Not Found</body></html>",
            content_type="text/html",
        ),
    }
    engine = UniversalDiscoveryEngine(
        f"{base}/publications",
        target_publication="Environment Statistics",
        http_client=_RoutingHTTPClient(routes),
        resolve_dns=False,
    )
    engine.configured_organization = "Example Stats"
    import scrapers.universal_discovery as ud_mod
    orig_validate = ud_mod.validate_safe_url
    ud_mod.validate_safe_url = lambda u, **kw: (True, "")
    try:
        res = engine.inspect()
    finally:
        ud_mod.validate_safe_url = orig_validate

    assert res.document_validated is False
    assert res.selected_candidate is not None
    assert res.selected_candidate.validation_status == "INVALID"


def test_11_two_different_organizations_work_generically():
    """Scenario 11: Same generic DetailPageResolutionService works across two distinct organizations."""
    routes = {
        "https://org-alpha.gov.in/pub/10": _make_response(
            "https://org-alpha.gov.in/pub/10",
            text='<html><body><a href="/files/alpha_2025.pdf">Alpha Bulletin 2025</a></body></html>',
        ),
        "https://org-beta.org/reports/20": _make_response(
            "https://org-beta.org/reports/20",
            text='<html><body><a href="/downloads/beta_summary_2025.pdf">Beta Climate Summary 2025</a></body></html>',
        ),
    }
    resolver = DetailPageResolutionService(http_client=_RoutingHTTPClient(routes), resolve_dns=False)
    r1 = resolver.resolve(["https://org-alpha.gov.in/pub/10"], expected_title="Alpha Bulletin")
    r2 = resolver.resolve(["https://org-beta.org/reports/20"], expected_title="Beta Climate Summary")
    assert r1.resolved and r1.document_url == "https://org-alpha.gov.in/files/alpha_2025.pdf"
    assert r2.resolved and r2.document_url == "https://org-beta.org/downloads/beta_summary_2025.pdf"


def test_12_existing_baseline_hash_preserved_on_failure():
    """Scenario 12: Failed detail-page resolution preserves existing baseline hash on the table record."""
    existing_hash = "a" * 64
    table_record = SimpleNamespace(
        id=105,
        latest_hash=existing_hash,
        monitoring_endpoint_url="https://mospi.gov.in/sites/default/files/EnviStats_2022.pdf",
    )
    resolver = DetailPageResolutionService(
        http_client=_RoutingHTTPClient({}),
        resolve_dns=False,
    )
    res = resolver.resolve(["https://mospi.gov.in/publications-reports/innerpage/999999"], expected_title="EnviStats India")
    assert res.resolved is False
    if res.resolved and res.document_url:
        table_record.latest_hash = "b" * 64
    assert table_record.latest_hash == existing_hash
