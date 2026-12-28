"""Unit tests for the centralized ScraperFactory."""

from __future__ import annotations

import pytest

from database.models import PublicationType, Source, UpdateFrequency
from scrapers.api_scraper import APIScraper
from scrapers.excel_scraper import CSVScraper, ExcelScraper
from scrapers.html_scraper import HTMLScraper
from scrapers.pdf_scraper import PDFScraper
from scrapers.scraper_factory import ScraperFactory, ScraperFactoryError, create_scraper


def _make_source(pub_type: PublicationType | str) -> Source:
    return Source(
        source_name="Test Source",
        organization="Test Org",
        source_url="https://example.com",
        publication_name="Test Pub",
        publication_type=pub_type,
        frequency=UpdateFrequency.DAILY,
    )


def test_factory_creates_correct_scraper_types() -> None:
    """Verify factory returns appropriate scraper subclasses for supported publication types."""
    factory = ScraperFactory()

    html_scraper = factory.get_scraper(_make_source(PublicationType.HTML))
    assert isinstance(html_scraper, HTMLScraper)

    pdf_scraper = factory.get_scraper(_make_source(PublicationType.PDF))
    assert isinstance(pdf_scraper, PDFScraper)

    api_scraper = factory.get_scraper(_make_source(PublicationType.API))
    assert isinstance(api_scraper, APIScraper)

    excel_scraper = factory.get_scraper(_make_source(PublicationType.EXCEL))
    assert isinstance(excel_scraper, ExcelScraper)

    csv_scraper = factory.get_scraper(_make_source(PublicationType.CSV))
    assert isinstance(csv_scraper, CSVScraper)


def test_create_scraper_convenience_function() -> None:
    """Verify create_scraper convenience function works as expected."""
    scraper = create_scraper(_make_source(PublicationType.HTML))
    assert isinstance(scraper, HTMLScraper)


def test_unsupported_publication_type_raises_error() -> None:
    """Verify factory raises ScraperFactoryError for unsupported or invalid types."""
    factory = ScraperFactory()
    source = _make_source("UNSUPPORTED_TYPE")

    with pytest.raises(ScraperFactoryError, match="Unsupported publication type string"):
        factory.get_scraper(source)
