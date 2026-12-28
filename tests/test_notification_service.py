"""Unit tests for NotificationService orchestration and audit logging."""

from __future__ import annotations

from unittest.mock import MagicMock
from sqlalchemy.orm import Session

from database.models import DeliveryStatus, NotificationLog, PublicationType, Source, UpdateFrequency
from email_notifications.email_service import EmailService, EmailServiceError
from scrapers.base_scraper import PublicationMetadata
from services.notification_service import NotificationService


def _make_source() -> Source:
    return Source(
        id=1,
        source_name="Monetary Policy Report",
        organization="Reserve Bank of India",
        source_url="https://rbi.org.in/mpr",
        publication_name="Monetary Policy Report 2026",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
    )


def test_notification_service_sends_email_and_logs(db_session: Session) -> None:
    """Verify NotificationService sends email and records NotificationLog entry in DB."""
    mock_email_service = MagicMock(spec=EmailService)
    mock_email_service.send_html_email.return_value = None

    service = NotificationService(
        provider="email",
        email_service=mock_email_service,
        default_recipients=["test@company.com"],
    )

    source = _make_source()
    metadata = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
    )

    result = service.send_publication_alert(source, metadata, session=db_session)
    db_session.commit()

    assert result.attempted == 1
    assert result.sent == 1
    assert result.failed == 0
    assert result.duplicate_skipped is False

    mock_email_service.send_html_email.assert_called_once()
    subject_arg = mock_email_service.send_html_email.call_args[1]["subject"]
    assert "RBI Monitor" in subject_arg

    # Verify NotificationLog table entry
    log_entry = db_session.query(NotificationLog).first()
    assert log_entry is not None
    assert log_entry.recipient == "test@company.com"
    assert log_entry.delivery_status == DeliveryStatus.SENT


def test_notification_service_handles_email_failure_gracefully(db_session: Session) -> None:
    """Verify failed email delivery records FAILED status in NotificationLog without crashing."""
    mock_email_service = MagicMock(spec=EmailService)
    mock_email_service.send_html_email.side_effect = EmailServiceError("SMTP Connection Refused")

    service = NotificationService(
        provider="email",
        email_service=mock_email_service,
        default_recipients=["fail@company.com"],
    )

    source = _make_source()
    metadata = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Monetary Policy Report 2026",
    )

    result = service.send_publication_alert(source, metadata, session=db_session)
    db_session.commit()

    assert result.attempted == 1
    assert result.sent == 0
    assert result.failed == 1

    log_entry = db_session.query(NotificationLog).first()
    assert log_entry is not None
    assert log_entry.delivery_status == DeliveryStatus.FAILED
    assert "SMTP Connection Refused" in (log_entry.error_message or "")


def test_unsupported_provider_fails_gracefully(db_session: Session) -> None:
    """Verify unsupported providers fail gracefully without crashing."""
    service = NotificationService(
        provider="teams",
        default_recipients=["teams@company.com"],
    )

    source = _make_source()
    metadata = PublicationMetadata(source_name=source.source_name)

    result = service.send_publication_alert(source, metadata, session=db_session)
    assert result.failed == 1
    assert "Provider 'teams' is not supported" in result.items[0].error_message
