"""Scraper package containing implementations for multiple source formats."""

from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.excel_scraper import CSVScraper, ExcelScraper
from scrapers.html_scraper import HTMLScraper, HTMLScraperSelectors
from scrapers.pdf_scraper import PDFScraper
from scrapers.scraper_factory import ScraperFactory, ScraperFactoryError, create_scraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult, access_source

__all__ = [
    "APIScraper",
    "BaseScraper",
    "CSVScraper",
    "ExcelScraper",
    "HTMLScraper",
    "HTMLScraperSelectors",
    "PDFScraper",
    "PublicationMetadata",
    "ScraperFactory",
    "ScraperFactoryError",
    "SourceAccessManager",
    "SourceAccessResult",
    "access_source",
    "create_scraper",
]
