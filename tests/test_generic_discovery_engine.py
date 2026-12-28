"""15-scenario regression suite for GenericInteractiveDiscoveryEngine."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List
from unittest.mock import MagicMock

import fitz
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    Source,
)
from scrapers.generic_discovery_engine import (
    CrawlLimits,
    GenericCandidate,
    GenericInteractiveDiscoveryEngine,
    detect_pagination_mechanism,
    extract_candidates_from_api_payload,
    extract_candidates_from_html,
    find_next_page_url,
    make_stable_candidate_id,
    score_and_rank_candidates,
)
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def _make_pdf(text: str) -> bytes:
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


PDF_DOT_2025_26 = _make_pdf("Department of Telecommunications Annual Report 2025-26")
PDF_OLDER_2023_24 = _make_pdf("Department of Telecommunications Annual Report 2023-24")
CSV_EXPORT_BYTES = b'State,Telephones_Per_100\n"India","85.4"\n"Kerala","112.1"\n'


class _FakeResp:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        content: bytes = b"",
        json_data: Any = None,
        headers: Dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.content = content if content else text.encode("utf-8")
        self._json = json_data
        self.headers = headers or {}

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("Not JSON")
        return self._json


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


# 1. Static listing with document on page 2 (DoT-style ?page=1 -> ?page=2)
def test_01_static_listing_document_on_page_2() -> None:
    p1 = """<html><body>
      <div class="doc"><a href="/files/other.pdf">Telecom Tariff Order 2025</a></div>
      <ul class="pagination"><a href="/documents?page=1">1</a><a href="/documents?page=2" rel="next">2</a></ul>
    </body></html>"""
    p2 = """<html><body>
      <div class="doc"><a href="/files/dot_ar_2025_26.pdf">Annual Report of DoT 2025-26</a></div>
      <ul class="pagination"><a href="/documents?page=1">1</a><a href="/documents?page=2">2</a></ul>
    </body></html>"""

    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text=p1, headers={"Content-Type": "text/html"})
        if "page=1" in url
        else _FakeResp(text=p2, headers={"Content-Type": "text/html"})
        if "page=2" in url
        else _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    )

    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/documents?page=1",
        publication_target="Annual Report of DoT",
        organization="Department of Telecommunications",
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate is not None
    assert out.selected_candidate.page_number == 2
    assert out.selected_candidate.period == "2025-2026"
    assert out.sha256 == hashlib.sha256(PDF_DOT_2025_26).hexdigest()


# 2. Listing with document on page 5
def test_02_static_listing_document_on_page_5() -> None:
    pages = {}
    for i in range(1, 6):
        nxt = f'<a href="/docs?page={i+1}" rel="next">Next</a>' if i < 5 else ""
        link = (
            '<a href="/files/ar_2025_26.pdf">Annual Report of DoT 2025-26</a>'
            if i == 5
            else f'<a href="/files/misc_{i}.pdf">Circular {i}</a>'
        )
        pages[f"page={i}"] = f"<html><body>{link}<div class='pagination'>{nxt}</div></body></html>"

    mock_http = MagicMock()

    def fake_get(url: str, **kw: Any) -> _FakeResp:
        for k, html in pages.items():
            if k in url:
                return _FakeResp(text=html, headers={"Content-Type": "text/html"})
        return _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http, limits=CrawlLimits(max_pages=8))
    out = eng.discover_and_acquire(
        source_url="https://example.gov.in/docs?page=1",
        publication_target="Annual Report of DoT",
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate is not None
    assert out.selected_candidate.page_number == 5
    assert out.diagnostics is not None
    assert out.diagnostics.pages_inspected == 5


# 3. JavaScript pagination via browser discovery hook
def test_03_js_pagination_via_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text="<html><body><div id='root'></div></body></html>", headers={"Content-Type": "text/html"})
        if "spa.gov.in/reports" in url
        else _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    )

    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    js_cand = GenericCandidate(
        candidate_id=make_stable_candidate_id("https://spa.gov.in/files/ar_2025_26.pdf", "Annual Report of DoT 2025-26"),
        title="Annual Report of DoT 2025-26",
        document_url="https://spa.gov.in/files/ar_2025_26.pdf",
        listing_url="https://spa.gov.in/reports",
        page_number=2,
        period="2025-2026",
        end_year=2026,
        document_format="PDF",
    )
    monkeypatch.setattr(
        eng,
        "_run_browser_discovery",
        lambda **kw: ([js_cand], {"website_type": "JS_RENDERED", "pagination_mechanism": "JS_PAGINATION", "pages_inspected": 2, "api_endpoints": []}),
    )
    out = eng.discover_and_acquire(
        source_url="https://spa.gov.in/reports",
        publication_target="Annual Report of DoT",
        allow_browser=True,
    )
    assert out.success is True
    assert out.diagnostics is not None
    assert out.diagnostics.pagination_mechanism == "JS_PAGINATION"
    assert out.selected_candidate is not None and out.selected_candidate.page_number == 2


# 4. API-driven pagination
def test_04_api_driven_pagination() -> None:
    mock_http = MagicMock()

    def fake_get(url: str, **kw: Any) -> _FakeResp:
        if "page=2" in url:
            return _FakeResp(
                json_data={
                    "data": [{"title": "Annual Report of DoT 2025-26", "file": "/files/dot_2025_26.pdf"}],
                    "pagination": {"current_page": 2, "last_page": 2},
                },
                headers={"Content-Type": "application/json"},
            )
        if "api/docs" in url:
            return _FakeResp(
                json_data={
                    "data": [{"title": "Telecom Policy 2024", "file": "/files/policy.pdf"}],
                    "pagination": {"current_page": 1, "last_page": 2, "next_page_url": "https://api.gov.in/api/docs?page=2"},
                },
                headers={"Content-Type": "application/json"},
            )
        return _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://api.gov.in/api/docs?page=1",
        publication_target="Annual Report of DoT",
        allow_browser=False,
    )
    assert out.success is True
    assert out.diagnostics is not None
    assert out.diagnostics.website_type == "REST_API"
    assert out.diagnostics.pagination_mechanism == "API_PAGINATION"


# 5. Search-based publication discovery
def test_05_search_based_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text="<html><body><input type='search' placeholder='Search'></body></html>", headers={"Content-Type": "text/html"})
        if "search.gov.in" in url and ".pdf" not in url
        else _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    )
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    searched = GenericCandidate(
        candidate_id=make_stable_candidate_id("https://search.gov.in/dot_2025_26.pdf", "Annual Report of DoT 2025-26"),
        title="Annual Report of DoT 2025-26",
        document_url="https://search.gov.in/dot_2025_26.pdf",
        listing_url="https://search.gov.in/docs",
        page_number=1,
        period="2025-2026",
        end_year=2026,
        document_format="PDF",
    )
    monkeypatch.setattr(
        eng,
        "_run_browser_discovery",
        lambda **kw: ([searched], {"website_type": "JS_RENDERED", "pagination_mechanism": "NONE", "pages_inspected": 1, "api_endpoints": []}),
    )
    out = eng.discover_and_acquire(
        source_url="https://search.gov.in/docs",
        publication_target="Annual Report of DoT",
        allow_browser=True,
    )
    assert out.success is True
    assert out.selected_candidate is not None and "Annual Report of DoT" in out.selected_candidate.title


# 6. Dropdown-based publication selection
def test_06_dropdown_based_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text="<html><body><select><option>Food Grain Bulletin</option></select></body></html>", headers={"Content-Type": "text/html"})
        if ".pdf" not in url
        else _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    )
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    dd_cand = GenericCandidate(
        candidate_id=make_stable_candidate_id("https://dfpd.gov.in/fgb_2026.pdf", "Food Grain Bulletin May 2026"),
        title="Food Grain Bulletin May 2026",
        document_url="https://dfpd.gov.in/fgb_2026.pdf",
        listing_url="https://dfpd.gov.in/reports",
        section="Food Grain Bulletin",
        page_number=1,
        end_year=2026,
        document_format="PDF",
    )
    monkeypatch.setattr(
        eng,
        "_run_browser_discovery",
        lambda **kw: ([dd_cand], {"website_type": "JS_RENDERED", "pagination_mechanism": "NONE", "pages_inspected": 1, "api_endpoints": []}),
    )
    out = eng.discover_and_acquire(
        source_url="https://dfpd.gov.in/reports",
        publication_target="Food Grain Bulletin",
        publication_section="Food Grain Bulletin",
        allow_browser=True,
    )
    assert out.success is True
    assert out.selected_candidate is not None and out.selected_candidate.section == "Food Grain Bulletin"


# 7. Infinite scrolling or Load More detection
def test_07_load_more_detection() -> None:
    html = "<html><body><div class='items'></div><button class='load-more'>Load More</button></body></html>"
    assert detect_pagination_mechanism(html, "https://example.gov.in/reports") == "LOAD_MORE"


# 8. Direct PDF download
def test_08_direct_pdf_download() -> None:
    mock_http = MagicMock()
    mock_http.get.return_value = _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/files/dot_ar_2025_26.pdf",
        publication_target="Annual Report of DoT",
        allow_browser=False,
    )
    assert out.success is True
    assert out.detected_format == "PDF"
    assert out.sha256 == hashlib.sha256(PDF_DOT_2025_26).hexdigest()


# 9. Browser-triggered PDF download (HTTP returns non-200/empty, browser download succeeds)
def test_09_browser_triggered_pdf_download(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_http = MagicMock()
    mock_http.get.return_value = _FakeResp(status_code=200, content=b"", headers={})
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    monkeypatch.setattr(eng, "_browser_download_sync", lambda url: (PDF_DOT_2025_26, "dot_2025_26.pdf"))

    out = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/files/dot_ar_2025_26.pdf",
        publication_target="Annual Report of DoT",
        allow_browser=True,
    )
    assert out.success is True
    assert out.detected_format == "PDF"
    assert out.sha256 == hashlib.sha256(PDF_DOT_2025_26).hexdigest()


# 10. API JSON listing vs separate CSV export validation
def test_10_api_json_with_separate_csv_export() -> None:
    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(
            json_data={"data": [{"title": "State-wise Telephones per 100 Population 2025-26", "download_url": "https://api.gov.in/export.csv"}]},
            headers={"Content-Type": "application/json"},
        )
        if "listing" in url
        else _FakeResp(content=CSV_EXPORT_BYTES, headers={"Content-Type": "text/csv"})
    )
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://api.gov.in/listing",
        publication_target="State-wise Telephones per 100 Population",
        allow_browser=False,
    )
    assert out.success is True
    assert out.detected_format == "CSV"
    assert out.sha256 == hashlib.sha256(CSV_EXPORT_BYTES).hexdigest()


# 11. Duplicate candidates across pages
def test_11_deduplicate_candidates_across_pages() -> None:
    c1 = GenericCandidate(
        candidate_id=make_stable_candidate_id("https://gov.in/ar.pdf", "Annual Report of DoT 2025-26"),
        title="Annual Report of DoT 2025-26",
        document_url="https://gov.in/ar.pdf",
        listing_url="https://gov.in/docs?page=1",
        page_number=1,
        end_year=2026,
    )
    c2 = GenericCandidate(
        candidate_id=make_stable_candidate_id("https://gov.in/ar.pdf", "Annual Report of DoT 2025-26"),
        title="Annual Report of DoT 2025-26",
        document_url="https://gov.in/ar.pdf",
        listing_url="https://gov.in/docs?page=2",
        page_number=2,
        end_year=2026,
    )
    ranked = score_and_rank_candidates([c1, c2], publication_target="Annual Report of DoT")
    assert len(ranked) == 1


# 12. Older edition appearing before newest edition
def test_12_older_edition_on_page_1_newer_on_page_2() -> None:
    p1 = """<html><body>
      <a href="/files/ar_2023_24.pdf">Annual Report of DoT 2023-24</a>
      <a href="/docs?page=2" rel="next">Next</a>
    </body></html>"""
    p2 = """<html><body>
      <a href="/files/ar_2025_26.pdf">Annual Report of DoT 2025-26</a>
    </body></html>"""

    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text=p1, headers={"Content-Type": "text/html"})
        if "page=1" in url
        else _FakeResp(text=p2, headers={"Content-Type": "text/html"})
        if "page=2" in url
        else _FakeResp(content=PDF_DOT_2025_26, headers={"Content-Type": "application/pdf"})
    )
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://gov.in/docs?page=1",
        publication_target="Annual Report of DoT",
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate is not None
    assert out.selected_candidate.period == "2025-2026"
    assert "ar_2025_26.pdf" in out.selected_candidate.document_url


# 13. Manually selected candidate remains unchanged during acquisition
def test_13_manual_candidate_selection_preserved() -> None:
    p1 = """<html><body>
      <a href="/files/ar_2023_24.pdf">Annual Report of DoT 2023-24</a>
      <a href="/files/ar_2025_26.pdf">Annual Report of DoT 2025-26</a>
    </body></html>"""
    target_id = make_stable_candidate_id("https://gov.in/files/ar_2023_24.pdf", "Annual Report of DoT 2023-24")

    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text=p1, headers={"Content-Type": "text/html"})
        if "docs" in url
        else _FakeResp(content=PDF_OLDER_2023_24, headers={"Content-Type": "application/pdf"})
    )
    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://gov.in/docs",
        publication_target="Annual Report of DoT",
        selected_candidate_id=target_id,
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate is not None
    assert out.selected_candidate.candidate_id == target_id
    assert "ar_2023_24.pdf" in out.selected_candidate.document_url


# 14. Pagination ending without a next page
def test_14_pagination_ends_cleanly_without_next_page() -> None:
    html = "<html><body><a href='/files/unrelated.pdf'>Other Report</a></body></html>"
    assert find_next_page_url(html, "https://gov.in/docs?page=1", 1) is None


# 15. Failed acquisition preserves existing baseline and sends no notification
def test_15_failed_acquisition_preserves_baseline(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = hashlib.sha256(PDF_DOT_2025_26).hexdigest()
    src = Source(
        source_name="Department of Telecommunications",
        source_url="https://www.dot.gov.in/documents?page=1",
        organization="Ministry of Communications",
        publication_name="Annual Report of DoT",
        publication_type="AUTO",
        access_method=AccessMethod.AUTO,
        frequency="DAILY",
        active=True,
    )
    db_session.add(src)
    db_session.flush()
    tbl = HBSTable(
        table_number="149",
        table_name="State-wise Telephones per 100 Population",
        organization="Ministry of Communications",
        source_id=src.id,
        website_url="https://www.dot.gov.in/documents?page=1",
        monitoring_endpoint_url="https://www.dot.gov.in/documents?page=1",
        publication_target="Annual Report of DoT",
        publication_name="Annual Report of DoT",
        publication_title="Annual Report of DoT",
        access_method=AccessMethod.AUTO,
        frequency="DAILY",
        active=True,
        current_hash=baseline,
    )
    db_session.add(tbl)
    db_session.flush()
    db_session.add(MonitoringState(table_id=tbl.id, table_number="149", current_sha256=baseline))
    db_session.commit()

    from scrapers.auto_scraper import AutoScraper
    from utils.exceptions import ScraperError

    monkeypatch.setattr(AutoScraper, "fetch", lambda self: (_ for _ in ()).throw(ScraperError("HTTP 403 / acquisition failed")))
    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )
    res = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)
    assert res.status not in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.UPDATED)
    db_session.refresh(tbl)
    assert tbl.current_hash == baseline
    notif_svc.send_publication_alert.assert_not_called()
    assert db_session.query(NotificationLog).count() == 0
