"""Application composition root and service dependency wiring."""

from __future__ import annotations

import logging
from typing import Callable, Dict, Optional

from sqlalchemy.orm import Session

from config.settings import settings
from database.database import session_scope
from database.models import PublicationType, Source
from email_notifications.email_service import EmailService
from scrapers.base_scraper import BaseScraper
from scrapers.scraper_factory import ScraperFactory
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService

logger = logging.getLogger(__name__)


def create_notification_service(
    email_service: Optional[EmailService] = None,
) -> NotificationService:
    """Build the notification service configured for SMTP email delivery."""
    recipient = settings.notification_recipient or settings.email_address or None
    default_recipients = (
        [r.strip() for r in recipient.replace(";", ",").split(",") if r.strip()]
        if recipient
        else []
    )
    return NotificationService(
        provider="email",
        email_service=email_service or EmailService(),
        default_recipients=default_recipients,
    )


def get_default_scraper_factory() -> Dict[PublicationType, Callable[[Source], BaseScraper]]:
    """Return default scraper factory mapping for all publication types."""
    from scrapers.scraper_factory import create_scraper

    return {
        PublicationType.HTML: lambda s: create_scraper(s),
        PublicationType.PDF: lambda s: create_scraper(s),
        PublicationType.API: lambda s: create_scraper(s),
        PublicationType.EXCEL: lambda s: create_scraper(s),
        PublicationType.CSV: lambda s: create_scraper(s),
    }


def create_monitor_service(
    session: Session,
    scraper_factory: Optional[object] = None,
    notification_recipient: Optional[str] = None,
    notification_service: Optional[NotificationService] = None,
) -> MonitorService:
    """Build the monitoring orchestrator with its dependencies."""
    factory = scraper_factory if scraper_factory is not None else ScraperFactory()
    recipient = notification_recipient or settings.notification_recipient or settings.email_address or None
    return MonitorService(
        session=session,
        comparison_service=ComparisonService(),
        notification_service=notification_service or create_notification_service(),
        scraper_factory=factory,
        notification_recipient=recipient,
    )


def initialize_services(session: Session) -> MonitorService:
    """Initialize and wire application services via dependency injection.

    Dependency flow:
        EmailService (SMTP) -> NotificationService -> ComparisonService & ScraperFactory -> MonitorService
    """
    logger.info("Initializing application services...")
    monitor_service = create_monitor_service(session=session)
    logger.info("Services initialized successfully.")
    return monitor_service


def run_single_pass(force_all: bool = True, schedule_type: str = "MANUAL") -> list:
    """Execute a single monitoring pass inside a transactional database session."""
    with session_scope() as session:
        monitor_svc = initialize_services(session)
        return monitor_svc.run(force_all=force_all, schedule_type=schedule_type)


__all__ = [
    "create_monitor_service",
    "create_notification_service",
    "get_default_scraper_factory",
    "initialize_services",
    "run_single_pass",
]
