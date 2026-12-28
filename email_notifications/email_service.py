"""Email notification service for monitoring alerts and summaries."""

from __future__ import annotations

import logging
import mimetypes
import re
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from smtplib import SMTP, SMTP_SSL, SMTPAuthenticationError, SMTPException
from typing import Any, Dict, List, Optional, Union

from config.settings import settings


class EmailServiceError(Exception):
    """Raised when the email service encounters a failure."""


@dataclass
class BulkEmailReportItem:
    """Represents the delivery status for an individual recipient."""

    recipient: str
    success: bool
    error_message: Optional[str] = None


class EmailService:
    """Service responsible only for sending email notifications."""

    EMAIL_REGEX = re.compile(
        r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
    )

    def __init__(
        self,
        smtp_server: str = settings.smtp_server,
        smtp_port: int = settings.smtp_port,
        email_username: str = settings.email_address,
        email_password: str = settings.email_password,
        smtp_use_tls: bool = settings.smtp_use_tls,
        smtp_timeout: int = getattr(settings, "smtp_timeout", 15),
        smtp_fallback_port: Optional[int] = getattr(settings, "smtp_fallback_port", 465),
    ) -> None:
        self.smtp_server = smtp_server
        self.smtp_port = smtp_port
        self.email_username = email_username
        self.email_password = email_password
        self.smtp_use_tls = smtp_use_tls
        self.smtp_timeout = smtp_timeout
        self.smtp_fallback_port = smtp_fallback_port
        self._server: Optional[Union[SMTP, SMTP_SSL]] = None
        self.logger = logging.getLogger(self.__class__.__name__)
        self.logger.debug(
            "EmailService initialized with smtp_server=%s smtp_port=%s fallback=%s timeout=%s",
            self.smtp_server,
            self.smtp_port,
            self.smtp_fallback_port,
            self.smtp_timeout,
        )

    def _create_server(self, host: str, port: int, timeout: int, use_tls: bool) -> Union[SMTP, SMTP_SSL]:
        """Create and authenticate an SMTP or SMTP_SSL connection."""
        context = ssl.create_default_context()
        clean_password = self.email_password.strip()

        if port == 465:
            self.logger.debug("Connecting to %s:%d using implicit TLS (SMTP_SSL)", host, port)
            server: Union[SMTP, SMTP_SSL] = SMTP_SSL(host, port, timeout=timeout, context=context)
            server.ehlo()
            server.login(self.email_username, clean_password)
            return server
        else:
            self.logger.debug("Connecting to %s:%d using STARTTLS", host, port)
            server = SMTP(host, port, timeout=timeout)
            server.ehlo()
            if use_tls:
                server.starttls(context=context)
                server.ehlo()
            server.login(self.email_username, clean_password)
            return server

    def connect(self) -> None:
        """Establish an authenticated TLS connection to the SMTP server with optional fallback."""
        if self._server is not None:
            self.logger.debug("SMTP connection already established")
            return

        if not self.email_username or not self.email_password or not self.smtp_server or self.email_password in ("", "your_password_here", "password", "your_email_password_here"):
            err_msg = "Email notification is not configured (missing SMTP server, email address, or password)"
            self.logger.warning(err_msg)
            raise EmailServiceError(err_msg)

        ports_to_try: List[int] = [self.smtp_port]
        if self.smtp_fallback_port and self.smtp_fallback_port != self.smtp_port:
            ports_to_try.append(self.smtp_fallback_port)

        attempts_summary: List[str] = []
        last_exc: Optional[Exception] = None

        for port in ports_to_try:
            try:
                self.logger.info("Attempting SMTP connection to %s:%d (timeout=%ds)...", self.smtp_server, port, self.smtp_timeout)
                server = self._create_server(
                    host=self.smtp_server,
                    port=port,
                    timeout=self.smtp_timeout,
                    use_tls=self.smtp_use_tls,
                )
                self._server = server
                self.logger.info("SMTP connection successfully established to %s:%d", self.smtp_server, port)
                return
            except SMTPAuthenticationError as exc:
                self.logger.exception("SMTP authentication failed on %s:%d", self.smtp_server, port)
                raise EmailServiceError(
                    "SMTP authentication failed. For Gmail, ensure 2-Step Verification is enabled and a 16-character Google App Password is used."
                ) from exc
            except (socket.timeout, TimeoutError) as exc:
                err = f"Port {port}: connection timed out after {self.smtp_timeout}s"
                attempts_summary.append(err)
                last_exc = exc
                self.logger.warning("SMTP connection to %s:%d timed out: %s", self.smtp_server, port, exc)
            except (ConnectionRefusedError, OSError, ConnectionError, SMTPException) as exc:
                err = f"Port {port}: {type(exc).__name__} ({exc})"
                attempts_summary.append(err)
                last_exc = exc
                self.logger.warning("SMTP connection to %s:%d failed: %s", self.smtp_server, port, exc)

        summary_str = "; ".join(attempts_summary)
        failure_msg = (
            f"SMTP connection to {self.smtp_server} failed on all attempted ports [{summary_str}]. "
            "The network/router/ISP may be blocking outbound SMTP connections (ports 587/465)."
        )
        self.logger.error(failure_msg)
        raise EmailServiceError(failure_msg) from last_exc

    def disconnect(self) -> None:
        """Close the SMTP connection cleanly."""
        if self._server is None:
            self.logger.debug("SMTP connection already closed")
            return

        try:
            self._server.quit()
            self.logger.info("SMTP connection disconnected")
        except Exception as exc:
            self.logger.debug("SMTP disconnect notice: %s", exc)
        finally:
            self._server = None

    def diagnose_connection(self) -> Dict[str, Any]:
        """Run non-destructive network and protocol diagnostics for the configured SMTP endpoint."""
        from utils.smtp_diagnostics import diagnose_smtp_connectivity
        ports = [self.smtp_port]
        if self.smtp_fallback_port and self.smtp_fallback_port not in ports:
            ports.append(self.smtp_fallback_port)
        return diagnose_smtp_connectivity(
            host=self.smtp_server,
            ports=ports,
            timeout=float(self.smtp_timeout),
        )

    def send_email(
        self,
        recipient: str,
        subject: str,
        body: str,
        attachments: Optional[List[str]] = None,
    ) -> None:
        """Send a plain text email to a single recipient."""
        if not self.validate_email(recipient):
            self.logger.error("Invalid recipient email address: %s", recipient)
            raise EmailServiceError(f"Invalid email address: {recipient}")

        message = EmailMessage()
        message["From"] = self.email_username
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(body)

        if attachments:
            self._attach_files(message, attachments)

        try:
            self.connect()
            assert self._server is not None
            self._server.send_message(message)
            self.logger.info("Email sent to %s", recipient)
        except SMTPException as exc:
            self.disconnect()
            self.logger.exception("Failed to send email to %s", recipient)
            raise EmailServiceError(f"Failed to send email to {recipient}: {exc}") from exc
        except Exception:
            self.disconnect()
            raise

    def send_html_email(
        self,
        recipient: str,
        subject: str,
        html_body: str,
        text_body: str,
        attachments: Optional[List[str]] = None,
    ) -> None:
        """Send an HTML email with a plain-text fallback."""
        if not self.validate_email(recipient):
            self.logger.error("Invalid recipient email address: %s", recipient)
            raise EmailServiceError(f"Invalid email address: {recipient}")

        message = EmailMessage()
        message["From"] = self.email_username
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(text_body)
        message.add_alternative(html_body, subtype="html")

        if attachments:
            self._attach_files(message, attachments)

        try:
            self.connect()
            assert self._server is not None
            self._server.send_message(message)
            self.logger.info("HTML email sent to %s", recipient)
        except SMTPException as exc:
            self.disconnect()
            self.logger.exception("Failed to send HTML email to %s", recipient)
            raise EmailServiceError(f"Failed to send HTML email to {recipient}: {exc}") from exc
        except Exception:
            self.disconnect()
            raise

    def send_bulk_email(
        self,
        recipients: List[str],
        subject: str,
        body: str,
        attachments: Optional[List[str]] = None,
        html_body: Optional[str] = None,
    ) -> List[BulkEmailReportItem]:
        """Send an email to multiple recipients individually."""
        report: List[BulkEmailReportItem] = []

        for recipient in recipients:
            if not self.validate_email(recipient):
                self.logger.warning("Skipping invalid recipient: %s", recipient)
                report.append(
                    BulkEmailReportItem(
                        recipient=recipient,
                        success=False,
                        error_message="Invalid email address",
                    )
                )
                continue

            try:
                if html_body is not None:
                    self.send_html_email(recipient, subject, html_body, body, attachments)
                else:
                    self.send_email(recipient, subject, body, attachments)
                report.append(
                    BulkEmailReportItem(recipient=recipient, success=True)
                )
            except EmailServiceError as exc:
                self.logger.error("Failed to send bulk email to %s: %s", recipient, exc)
                report.append(
                    BulkEmailReportItem(
                        recipient=recipient,
                        success=False,
                        error_message=str(exc),
                    )
                )

        return report

    def build_subject(
        self,
        source_name: str,
        publication_name: str,
        publication_year: Optional[int] = None,
    ) -> str:
        """Build an email subject line for publication notifications."""
        subject = f"RBI Monitor Alert: {source_name} - {publication_name}"
        if publication_year is not None:
            subject = f"{subject} ({publication_year})"
        return subject

    def build_text_body(
        self,
        source_name: str,
        publication_name: str,
        publication_year: Optional[int],
        publication_date: Optional[datetime],
        detection_time: datetime,
        summary_of_changes: str,
        dashboard_link: Optional[str] = None,
    ) -> str:
        """Build a plain-text email body using notification metadata."""
        parts: List[str] = [
            f"Source Name: {source_name}",
            f"Publication Name: {publication_name}",
        ]

        if publication_year is not None:
            parts.append(f"Publication Year: {publication_year}")

        if publication_date is not None:
            parts.append(f"Publication Date: {publication_date:%Y-%m-%d}")

        parts.append(f"Detection Time: {detection_time:%Y-%m-%d %H:%M:%S %Z}")
        parts.append("\nSummary of Changes:")
        parts.append(summary_of_changes)

        if dashboard_link:
            parts.append("\nDashboard Link:")
            parts.append(dashboard_link)

        return "\n".join(parts)

    def validate_email(self, email_address: str) -> bool:
        """Validate that the recipient email address is syntactically correct."""
        if not email_address or not isinstance(email_address, str):
            return False
        return bool(self.EMAIL_REGEX.fullmatch(email_address.strip()))

    def test_connection(self) -> bool:
        """Test the SMTP connection and credentials."""
        try:
            self.connect()
            return True
        except (EmailServiceError, Exception) as exc:
            self.logger.warning("SMTP connection test failed: %s", exc)
            return False
        finally:
            self.disconnect()

    def _attach_files(self, message: EmailMessage, attachments: List[str]) -> None:
        for attachment_path in attachments:
            path = Path(attachment_path)
            if not path.exists() or not path.is_file():
                self.logger.error("Attachment not found: %s", attachment_path)
                raise EmailServiceError(f"Attachment not found: {attachment_path}")

            if path.suffix.lower() != ".pdf":
                self.logger.error("Unsupported attachment type: %s", attachment_path)
                raise EmailServiceError("Only PDF attachments are supported.")

            content_type, encoding = mimetypes.guess_type(path.name)
            if content_type is None:
                content_type = "application/pdf"

            maintype, subtype = content_type.split("/", 1)
            with path.open("rb") as attachment_file:
                message.add_attachment(
                    attachment_file.read(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=path.name,
                )


__all__ = ["BulkEmailReportItem", "EmailService", "EmailServiceError"]
