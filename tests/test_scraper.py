"""Tests for scraper implementations (HTML, PDF, API, Excel)."""

from __future__ import annotations

from database.models import PublicationType, Source, UpdateFrequency
from scrapers.api_scraper import APIScraper
from scrapers.excel_scraper import ExcelScraper
from scrapers.html_scraper import HTMLScraper, HTMLScraperSelectors
from scrapers.pdf_scraper import PDFScraper


def test_html_scraper_year_fallback_to_title() -> None:
    """Verify HTMLScraper falls back to publication title when publication_year selector is missing."""
    source = Source(
        source_name="RBI Press Release",
        organization="RBI",
        source_url="https://example.com/pr",
        publication_name="Press Release",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    selectors = HTMLScraperSelectors(publication_title="a")
    scraper = HTMLScraper(source, selectors=selectors)

    html_bytes = b'<html><body><a href="https://example.com/report2026.pdf">Monetary Policy Report 2026 Release</a></body></html>'
    metadata = scraper.extract_metadata(html_bytes)

    assert metadata.publication_title == "Monetary Policy Report 2026 Release"
    assert metadata.publication_year == 2026


def test_pdf_scraper_extract_hash_and_title() -> None:
    """Verify PDFScraper extracts SHA-256 hash and title."""
    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 72), "Weekly PDF Supplement 2026")
    pdf_bytes = doc.tobytes()
    doc.close()

    source = Source(
        source_name="PDF Report",
        organization="RBI",
        source_url="https://example.com/report.pdf",
        publication_name="Weekly PDF Supplement 2026",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.WEEKLY,
    )
    scraper = PDFScraper(source)
    metadata = scraper.extract_metadata(pdf_bytes)

    assert metadata.source_name == "PDF Report"
    assert metadata.file_hash is not None
    assert len(metadata.file_hash) == 64
    assert metadata.publication_year == 2026


def test_api_scraper_extract_json() -> None:
    """Verify APIScraper parses JSON response."""
    source = Source(
        source_name="RBI API",
        organization="RBI",
        source_url="https://example.com/api/v1/data",
        publication_name="API Data Feed",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.DAILY,
    )
    scraper = APIScraper(source)
    json_bytes = b'{"title": "RBI Bulletin 2026", "updated_at": "2026-08-01"}'
    metadata = scraper.extract_metadata(json_bytes)

    assert metadata.publication_title == "RBI Bulletin 2026"
    assert metadata.publication_year == 2026


def test_excel_scraper_extract_hash() -> None:
    """Verify ExcelScraper generates hash and metadata."""
    source = Source(
        source_name="Excel Report",
        organization="RBI",
        source_url="https://example.com/data.xlsx",
        publication_name="Statistical Table 2026",
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.MONTHLY,
    )
    scraper = ExcelScraper(source)
    excel_bytes = b"dummy excel file payload"
    metadata = scraper.extract_metadata(excel_bytes)

    assert metadata.file_name == "data.xlsx"
    assert metadata.publication_year == 2026
    assert metadata.file_hash is not None
