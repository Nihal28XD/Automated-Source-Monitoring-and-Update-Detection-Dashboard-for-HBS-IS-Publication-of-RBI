"""Centralized factory for instantiating format-specific scrapers."""

from __future__ import annotations

import logging
from typing import Any, Dict, Type

from database.models import PublicationType, Source
from scrapers.api_scraper import APIScraper
from scrapers.auto_scraper import AutoScraper
from scrapers.base_scraper import BaseScraper
from scrapers.dashboard_scraper import DashboardScraper
from scrapers.excel_scraper import CSVScraper, ExcelScraper
from scrapers.html_scraper import HTMLScraper
from scrapers.pdf_scraper import PDFScraper
from scrapers.playwright_scraper import PlaywrightScraper
from scrapers.publication_listing_scraper import PublicationListingScraper

logger = logging.getLogger(__name__)


class ScraperFactoryError(ValueError):
    """Exception raised when scraper instantiation fails due to unsupported publication types."""


class ScraperFactory:
    """Production scraper factory with dependency injection and custom registry support."""

    def __init__(self, registry: Dict[PublicationType, Type[BaseScraper]] | None = None) -> None:
        """Initialize factory with default or injected scraper mapping."""
        self._registry: Dict[PublicationType, Type[BaseScraper]] = (
            registry
            if registry is not None
            else {
                PublicationType.AUTO: AutoScraper,
                PublicationType.HTML: HTMLScraper,
                PublicationType.PDF: PDFScraper,
                PublicationType.API: APIScraper,
                PublicationType.EXCEL: ExcelScraper,
                PublicationType.CSV: CSVScraper,
                PublicationType.JSON: APIScraper,
                PublicationType.INTERACTIVE_DASHBOARD: DashboardScraper,
                PublicationType.PUBLICATION_LISTING: PublicationListingScraper,
            }
        )

    def register(self, publication_type: PublicationType, scraper_cls: Type[BaseScraper]) -> None:
        """Register or override a scraper implementation for a publication type."""
        self._registry[publication_type] = scraper_cls
        logger.debug("Registered scraper class %s for publication type %s", scraper_cls.__name__, publication_type)

    def get_scraper(self, source: Source, **kwargs: Any) -> BaseScraper:
        """Instantiate and return the appropriate scraper for a given source.

        Args:
            source: Monitored Source ORM object.
            **kwargs: Additional keyword arguments passed to the scraper constructor.

        Returns:
            An instance of BaseScraper corresponding to source.publication_type (or AutoScraper by default).

        Raises:
            ScraperFactoryError: If source.publication_type is unsupported.
        """
        use_browser = kwargs.pop("use_browser", False) or kwargs.pop("browser_required", False)
        pub_type = kwargs.get("publication_type") or getattr(source, "publication_type", None)
        if use_browser and pub_type not in (PublicationType.DASHBOARD, PublicationType.INTERACTIVE_DASHBOARD):
            logger.debug("Instantiating PlaywrightScraper (browser automation) for source %s", source.source_name)
            return PlaywrightScraper(source, **kwargs)

        pub_type = kwargs.pop("publication_type", None) or getattr(source, "publication_type", None)
        # Default to AUTO if publication_type is not configured
        if not pub_type:
            logger.debug("No explicit publication_type configured for source %s; using AutoScraper.", source.source_name)
            return AutoScraper(source, **kwargs)

        # Normalize string to Enum if string was passed on ORM object
        if isinstance(pub_type, str):
            try:
                pub_type = PublicationType(pub_type)
            except Exception:
                matched_type = None
                for p in PublicationType:
                    if p.value.lower() == pub_type.lower() or p.name.lower() == pub_type.lower():
                        matched_type = p
                        break
                if not matched_type:
                    raise ScraperFactoryError(
                        f"Unsupported publication type string: {pub_type!r} for source {source.source_name!r}."
                    )
                pub_type = matched_type

        scraper_cls = self._registry.get(pub_type)
        if not scraper_cls:
            valid_types = [t.value for t in self._registry.keys()]
            raise ScraperFactoryError(
                f"Unsupported publication type {pub_type!r} for source {source.source_name!r}. "
                f"Supported types are: {valid_types}."
            )

        logger.debug("Instantiating %s for source %s", scraper_cls.__name__, source.source_name)
        return scraper_cls(source, **kwargs)


# Module-level default factory instance and convenience function
_default_factory = ScraperFactory()


def create_scraper(source: Source, **kwargs: Any) -> BaseScraper:
    """Convenience function to create a scraper using the default factory instance."""
    return _default_factory.get_scraper(source, **kwargs)


get_scraper = create_scraper

__all__ = ["ScraperFactory", "ScraperFactoryError", "create_scraper", "get_scraper"]

