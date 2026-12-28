"""Notification management service for alert delivery and logging."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import (
    DeliveryStatus,
    HBSTable,
    NotificationLog,
    NotificationType,
    Source,
)
from email_notifications.email_service import EmailService, EmailServiceError
from scrapers.base_scraper import PublicationMetadata
from utils.exceptions import NotificationError
from utils.helpers import get_current_ist

logger = logging.getLogger(__name__)


@dataclass
class NotificationRecipientResult:
    """Status for an individual notification recipient."""

    recipient: str
    sent: bool
    error_message: Optional[str] = None


@dataclass
class NotificationResult:
    """Aggregated outcome for a notification delivery attempt."""

    attempted: int
    sent: int
    failed: int
    items: List[NotificationRecipientResult]
    duplicate_skipped: bool = False


def determine_change_type(
    comparison_result: Optional[Any],
    previous_metadata: Optional[PublicationMetadata],
    current_metadata: PublicationMetadata,
) -> str:
    """Classify the detected update into NEW PUBLICATION EDITION, PUBLICATION FILE REVISED, or OTHER METADATA CHANGE."""
    if comparison_result is not None and getattr(comparison_result, "changed_fields", None):
        changed = set(comparison_result.changed_fields)
        edition_fields = {
            "publication_title",
            "publication_period",
            "publication_date",
            "publication_url",
            "publication_year",
        }
        if changed.intersection(edition_fields):
            return "NEW PUBLICATION EDITION"
        if "file_hash" in changed:
            return "PUBLICATION FILE REVISED"
        return "OTHER METADATA CHANGE"

    # Fallback heuristic if comparison_result is not provided
    if previous_metadata is not None:
        if (
            (previous_metadata.publication_title != current_metadata.publication_title)
            or (previous_metadata.publication_period != current_metadata.publication_period)
            or (previous_metadata.publication_date != current_metadata.publication_date)
            or (previous_metadata.publication_url != current_metadata.publication_url)
        ):
            return "NEW PUBLICATION EDITION"
        if previous_metadata.file_hash != current_metadata.file_hash:
            return "PUBLICATION FILE REVISED"
        return "OTHER METADATA CHANGE"

    return "NEW PUBLICATION EDITION"


class NotificationService:
    """Coordinates notification delivery and audit logging for monitoring events."""

    def __init__(
        self,
        provider: str = "email",
        email_service: Optional[EmailService] = None,
        default_recipients: Optional[List[str]] = None,
    ) -> None:
        """Initialize the notification service."""
        self.provider = provider
        self._email_service = email_service or EmailService()
        self.default_recipients = (
            default_recipients
            if default_recipients is not None
            else self._get_configured_recipients()
        )
        self.logger = logging.getLogger(self.__class__.__name__)

    def _get_configured_recipients(self) -> List[str]:
        """Read and validate configured email recipients from settings."""
        raw_recipients = settings.notification_recipient or settings.email_address or ""
        recipients = [
            r.strip()
            for r in raw_recipients.replace(";", ",").split(",")
            if r.strip()
        ]
        return recipients

    def should_notify(
        self,
        source_id: int,
        publication_url: Optional[str],
        file_hash: Optional[str],
        session: Session,
        publication_title: Optional[str] = None,
        hbs_table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        is_content_changed: bool = False,
    ) -> bool:
        """Check database logs to prevent duplicate notifications for the same publication.

        Returns True if a successful notification has NOT been sent for this publication.
        """
        if not session:
            return True

        stmt = select(NotificationLog).where(
            NotificationLog.delivery_status == DeliveryStatus.SENT,
        )
        if hbs_table_id is not None:
            stmt = stmt.where(NotificationLog.hbs_table_id == hbs_table_id)
        else:
            stmt = stmt.where(NotificationLog.source_id == source_id)

        existing_logs = session.scalars(stmt).all()
        if not existing_logs:
            return True

        clean_hash = file_hash.strip().lower() if file_hash else None

        for log in existing_logs:
            # If table_number is provided, make sure log subject references this table
            if table_number and f"Table {table_number}" not in log.subject and f"Table {table_number}:" not in log.subject:
                continue

            # If this is a content change (or new hash), check if THIS exact hash was already notified
            if clean_hash and log.error_message and f"sha-256:{clean_hash}" in log.error_message.lower():
                self.logger.info(
                    "Duplicate notification suppressed for hash=%s source_id=%s hbs_table_id=%s",
                    clean_hash,
                    source_id,
                    hbs_table_id,
                )
                return False

            # If this alert is specifically for revised content, do not suppress on old title/URL matching
            if is_content_changed:
                continue

            # If log has a recorded hash that differs from current hash, do not suppress
            if clean_hash and log.error_message and "sha-256:" in log.error_message.lower():
                # Recorded hash is different from current hash; this is a revision, not duplicate
                continue

            if publication_url and (
                publication_url in log.subject
                or (log.error_message and publication_url in log.error_message)
            ):
                self.logger.info(
                    "Duplicate notification suppressed for source_id=%s hbs_table_id=%s url=%s",
                    source_id,
                    hbs_table_id,
                    publication_url,
                )
                return False
            if publication_title and publication_title in log.subject:
                self.logger.info(
                    "Duplicate notification suppressed for source_id=%s hbs_table_id=%s title=%s",
                    source_id,
                    hbs_table_id,
                    publication_title,
                )
                return False

        return True

    def send_publication_alert(
        self,
        source: Source,
        metadata: PublicationMetadata,
        hbs_table: Optional[HBSTable] = None,
        previous_metadata: Optional[PublicationMetadata] = None,
        comparison_result: Optional[Any] = None,
        access_method_used: Optional[str] = None,
        session: Optional[Session] = None,
        recipients: Optional[List[str]] = None,
        change_summary: Optional[str] = None,
    ) -> NotificationResult:
        """Generate and dispatch a publication alert email to all configured recipients.

        Args:
            source: Monitored Source object.
            metadata: Extracted publication metadata.
            hbs_table: Optional specific HBSTable object triggering this notification.
            previous_metadata: Optional previous successful baseline metadata.
            comparison_result: Optional ComparisonResult detailing detected changes.
            access_method_used: Optional access method used for acquisition.
            session: Optional SQLAlchemy session for persisting NotificationLog entries.
            recipients: Optional override list of recipient emails.
            change_summary: Optional summary of changed fields.

        Returns:
            NotificationResult detailing delivery outcome per recipient.
        """
        target_recipients = recipients or self.default_recipients
        if not target_recipients:
            self.logger.warning(
                "No notification recipients configured for source %s", source.source_name
            )
            return NotificationResult(
                attempted=0, sent=0, failed=0, items=[], duplicate_skipped=False
            )

        # Table & Source metadata extraction
        table_num_str = getattr(hbs_table, "table_number", None) if hbs_table else None
        table_name_str = getattr(hbs_table, "table_name", None) if hbs_table else None
        org_str = (
            getattr(hbs_table, "organization", None)
            or getattr(source, "organization", None)
            or "Reserve Bank of India"
        )
        source_name_str = source.source_name or "RBI Source"
        endpoint_str = (
            getattr(hbs_table, "monitoring_endpoint_url", None)
            or getattr(source, "source_url", "")
            or "N/A"
        )

        pub_target_str = (
            getattr(hbs_table, "publication_target", None)
            or getattr(metadata, "publication_target", None)
            or "N/A"
        )
        pub_title = (
            metadata.publication_title
            or (getattr(hbs_table, "publication_name", None) if hbs_table else None)
            or source.publication_name
            or "N/A"
        )
        pub_period = metadata.publication_period or getattr(previous_metadata, "publication_period", "N/A") or "N/A"
        pub_date = (
            metadata.publication_date.strftime("%Y-%m-%d")
            if isinstance(metadata.publication_date, datetime)
            else (str(metadata.publication_date) if metadata.publication_date else "N/A")
        )
        pub_url = metadata.publication_url or endpoint_str
        file_name_str = metadata.file_name or (pub_url.split("/")[-1].split("?")[0] if "/" in pub_url else "N/A")

        # Change detection details
        change_type_str = determine_change_type(comparison_result, previous_metadata, metadata)
        prev_pub_str = (
            previous_metadata.publication_title
            if (previous_metadata and previous_metadata.publication_title)
            else "N/A (Initial Baseline)"
        )
        prev_hash_str = (
            previous_metadata.file_hash
            if (previous_metadata and previous_metadata.file_hash)
            else "N/A"
        )
        curr_hash_str = metadata.file_hash or "N/A"

        now_dt = datetime.now(timezone.utc)
        now_ist_dt = get_current_ist(now_dt)
        detected_at_str = f"{now_dt.strftime('%Y-%m-%d %H:%M:%S UTC')} ({now_ist_dt.strftime('%Y-%m-%d %H:%M:%S IST')})"

        # Access & Notification
        access_str = access_method_used or getattr(hbs_table, "access_method", None) or "AUTO"
        summary_text = change_summary or getattr(metadata, "remarks", None) or "New publication detected."

        is_pub_listing = (
            getattr(metadata, "target_type", None) == "PUBLICATION_LISTING"
            or getattr(hbs_table, "target_type", None) == "PUBLICATION_LISTING"
            or bool(getattr(hbs_table, "publication_parameters", None))
        )

        uploaded_date_str = getattr(metadata, "uploaded_date", None) or "N/A"
        doc_download_url = getattr(metadata, "document_url", None) or pub_url

        is_content_changed = (change_type_str == "PUBLICATION FILE REVISED")

        # Subject formulation: clearly identifies the exact HBS-IS table or Publication Listing
        if is_pub_listing:
            cat_label = (
                getattr(hbs_table, "publication_section", None)
                or getattr(metadata, "publication_section", None)
                or (f"Table {table_num_str}: {table_name_str}" if table_num_str and table_name_str else (f"Table {table_num_str}" if table_num_str else source_name_str))
            )
            period_label = getattr(metadata, "publication_label", None) or pub_title or pub_period
            if is_content_changed:
                subject = f"[RBI Monitor] Publication Content Changed – {cat_label} – {period_label}"
            else:
                subject = f"[RBI Monitor] New Publication – {cat_label} – {period_label}"
        elif table_num_str:
            if is_content_changed:
                subject = f"[RBI Monitor] Publication Content Changed - Table {table_num_str}: {table_name_str}" if table_name_str else f"[RBI Monitor] Publication Content Changed - HBS-IS Table {table_num_str}"
            else:
                subject = f"[RBI Monitor] New Publication Detected - Table {table_num_str}: {table_name_str}" if table_name_str else f"[RBI Monitor] New Publication Detected - HBS-IS Table {table_num_str}"
        else:
            if is_content_changed:
                subject = f"[RBI Monitor] Publication Content Changed - {source_name_str}"
            else:
                subject = f"[RBI Monitor] New Publication Detected - {source_name_str}"

        # Duplicate suppression check
        hbs_table_id = getattr(hbs_table, "id", None) if hbs_table else None
        if session and not self.should_notify(
            source.id,
            pub_url,
            metadata.file_hash,
            session,
            pub_title,
            hbs_table_id=hbs_table_id,
            table_number=table_num_str,
            is_content_changed=is_content_changed,
        ):
            self.logger.info(
                "Skipping duplicate notification for source %s table %s (%s)",
                source.source_name,
                table_num_str or "N/A",
                pub_title,
            )
            return NotificationResult(
                attempted=0, sent=0, failed=0, items=[], duplicate_skipped=True
            )

        # Build Structured Plain-Text Email Body
        if is_pub_listing:
            cat_label = (
                getattr(hbs_table, "publication_section", None)
                or getattr(metadata, "publication_section", None)
                or (f"Table {table_num_str}: {table_name_str}" if table_num_str and table_name_str else (f"Table {table_num_str}" if table_num_str else source_name_str))
            )
            text_body = (
                f"==================================================\n"
                f"RBI MONITOR — NEW PUBLICATION DETECTED\n"
                f"==================================================\n\n"
                f"A new publication was detected.\n\n"
                f"Category / Section: {cat_label}\n"
                f"Previous Publication: {prev_pub_str}\n"
                f"New Publication: {pub_title}\n"
                f"Uploaded Date: {uploaded_date_str}\n"
                f"Document URL: {doc_download_url}\n"
                f"SHA-256: {curr_hash_str}\n"
                f"Detected At: {detected_at_str}\n\n"
                f"HBS-IS TABLE\n"
                f"Table Number: {table_num_str or 'N/A'}\n"
                f"Table Name: {table_name_str or 'N/A'}\n"
                f"Organization: {org_str}\n\n"
                f"SOURCE\n"
                f"Source Name: {source_name_str}\n"
                f"Monitoring Endpoint: {endpoint_str}\n"
                f"Access Method Used: {access_str}\n\n"
                f"SUMMARY OF CHANGES:\n"
                f"{summary_text}\n\n"
                f"--------------------------------------------------\n"
                f"View Publication Online: {pub_url}\n"
                f"--------------------------------------------------\n\n"
                f"Automated notification from RBI Source Monitoring System.\n"
            )
        else:
            text_body = (
                f"==================================================\n"
                f"RBI MONITOR — NEW PUBLICATION DETECTED\n"
                f"==================================================\n\n"
                f"A new publication was detected.\n\n"
                f"Publication: {pub_title}\n"
                f"Publication Period: {pub_period}\n"
                f"Uploaded Date: {uploaded_date_str}\n"
                f"Previous Publication: {prev_pub_str}\n"
                f"Document: {doc_download_url}\n"
                f"Detected At: {detected_at_str}\n\n"
            f"HBS-IS TABLE\n"
            f"Table Number: {table_num_str or 'N/A'}\n"
            f"Table Name: {table_name_str or 'N/A'}\n"
            f"Organization: {org_str}\n\n"
            f"SOURCE\n"
            f"Source Name: {source_name_str}\n"
            f"Monitoring Endpoint: {endpoint_str}\n\n"
            f"LATEST PUBLICATION\n"
            f"Publication Target: {pub_target_str}\n"
            f"Publication Title: {pub_title}\n"
            f"Publication Period: {pub_period}\n"
            f"Uploaded Date: {uploaded_date_str}\n"
            f"Publication Date: {pub_date}\n"
            f"Document URL: {doc_download_url}\n"
            f"Publication URL: {pub_url}\n"
            f"File Name: {file_name_str}\n\n"
            f"CHANGE DETECTION\n"
            f"Change Type: {change_type_str}\n"
            f"Previous Publication: {prev_pub_str}\n"
            f"Previous SHA-256: {prev_hash_str}\n"
            f"Current SHA-256: {curr_hash_str}\n"
            f"Detected At: {detected_at_str}\n\n"
            f"ACCESS\n"
            f"Access Method Used: {access_str}\n\n"
            f"SUMMARY OF CHANGES:\n"
            f"{summary_text}\n\n"
            f"--------------------------------------------------\n"
            f"View Publication Online: {pub_url}\n"
            f"--------------------------------------------------\n\n"
            f"Automated notification from RBI Source Monitoring System.\n"
        )

        # Build Structured HTML Email Body
        table_header_sub = (
            f"Table {table_num_str} — {table_name_str}"
            if table_num_str
            else source_name_str
        )
        badge_color = "#059669" if change_type_str == "NEW PUBLICATION EDITION" else "#0284c7"

        html_body = (
            f'<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;line-height:1.5;color:#1e293b;max-width:680px;margin:0 auto;padding:16px;background:#f8fafc;">'
            f'<div style="background:#0f172a;color:#ffffff;padding:20px 24px;border-radius:8px 8px 0 0;text-align:left;">'
            f'<div style="font-size:12px;font-weight:600;letter-spacing:1px;color:#38bdf8;text-transform:uppercase;margin-bottom:4px;">RBI Source Monitoring Alert</div>'
            f'<h2 style="margin:0;font-size:20px;font-weight:700;color:#ffffff;">New Publication Detected</h2>'
            f'<div style="margin-top:6px;font-size:14px;color:#94a3b8;">{table_header_sub}</div>'
            f'</div>'
            f'<div style="border:1px solid #e2e8f0;border-top:none;padding:24px;border-radius:0 0 8px 8px;background:#ffffff;">'
            
            # HBS-IS TABLE SECTION
            f'<h3 style="font-size:14px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin:0 0 10px 0;padding-bottom:6px;border-bottom:2px solid #e2e8f0;">🏛️ HBS-IS Table</h3>'
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:18px;font-size:14px;">'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;width:160px;">Table Number</td><td style="padding:6px 0;font-weight:700;color:#0f172a;"><span style="background:#e0f2fe;color:#0369a1;padding:2px 8px;border-radius:4px;">{table_num_str or "N/A"}</span></td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Table Name</td><td style="padding:6px 0;font-weight:600;color:#0f172a;">{table_name_str or "N/A"}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Organization</td><td style="padding:6px 0;color:#334155;">{org_str}</td></tr>'
            f'</table>'

            # SOURCE SECTION
            f'<h3 style="font-size:14px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin:18px 0 10px 0;padding-bottom:6px;border-bottom:2px solid #e2e8f0;">🌐 Monitored Source</h3>'
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:18px;font-size:14px;">'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;width:160px;">Source Name</td><td style="padding:6px 0;color:#334155;">{source_name_str}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Monitoring Endpoint</td><td style="padding:6px 0;"><a href="{endpoint_str}" style="color:#0284c7;text-decoration:none;word-break:break-all;" target="_blank">{endpoint_str}</a></td></tr>'
            f'</table>'

            # LATEST PUBLICATION SECTION
            f'<h3 style="font-size:14px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin:18px 0 10px 0;padding-bottom:6px;border-bottom:2px solid #e2e8f0;">📑 Latest Publication</h3>'
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:18px;font-size:14px;">'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;width:160px;">Publication Target</td><td style="padding:6px 0;font-weight:600;color:#0f172a;">{pub_target_str}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Publication Title</td><td style="padding:6px 0;font-weight:700;color:#0f172a;">{pub_title}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Publication Period</td><td style="padding:6px 0;color:#334155;">{pub_period}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Publication Date</td><td style="padding:6px 0;color:#334155;">{pub_date}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">File Name</td><td style="padding:6px 0;color:#334155;"><code>{file_name_str}</code></td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Publication URL</td><td style="padding:6px 0;"><a href="{pub_url}" style="color:#0284c7;text-decoration:none;word-break:break-all;" target="_blank">{pub_url}</a></td></tr>'
            f'</table>'

            # CHANGE DETECTION SECTION
            f'<h3 style="font-size:14px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin:18px 0 10px 0;padding-bottom:6px;border-bottom:2px solid #e2e8f0;">🔍 Change Detection & Cryptographic Hashes</h3>'
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:18px;font-size:14px;">'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;width:160px;">Change Type</td><td style="padding:6px 0;"><span style="background:{badge_color};color:#ffffff;padding:3px 10px;border-radius:12px;font-weight:600;font-size:12px;">{change_type_str}</span></td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Previous Publication</td><td style="padding:6px 0;color:#475569;">{prev_pub_str}</td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Previous SHA-256</td><td style="padding:6px 0;"><div style="font-family:Consolas,monospace;font-size:11px;background:#f1f5f9;color:#475569;padding:4px 8px;border-radius:4px;word-break:break-all;">{prev_hash_str}</div></td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Current SHA-256</td><td style="padding:6px 0;"><div style="font-family:Consolas,monospace;font-size:11px;background:#f1f5f9;color:#0f172a;padding:4px 8px;border-radius:4px;word-break:break-all;font-weight:600;">{curr_hash_str}</div></td></tr>'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;">Detected At</td><td style="padding:6px 0;color:#334155;">{detected_at_str}</td></tr>'
            f'</table>'

            # ACCESS & DISPATCH SECTION
            f'<h3 style="font-size:14px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin:18px 0 10px 0;padding-bottom:6px;border-bottom:2px solid #e2e8f0;">⚙️ Acquisition & Dispatch</h3>'
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:18px;font-size:14px;">'
            f'<tr><td style="padding:6px 0;color:#64748b;font-weight:600;width:160px;">Access Method Used</td><td style="padding:6px 0;font-weight:600;color:#0f172a;">{access_str}</td></tr>'
            f'</table>'

            # SUMMARY BLOCK
            f'<div style="background:#f8fafc;border-left:4px solid #0284c7;padding:12px 16px;margin:20px 0;border-radius:0 4px 4px 0;">'
            f'<strong style="color:#0369a1;display:block;margin-bottom:4px;font-size:13px;text-transform:uppercase;letter-spacing:0.5px;">Summary of Changes:</strong>'
            f'<p style="margin:0;font-size:14px;color:#334155;">{summary_text}</p></div>'

            # ACTION BUTTON
            f'<div style="text-align:center;margin-top:24px;margin-bottom:12px;">'
            f'<a href="{pub_url}" style="background:#0284c7;color:#ffffff;text-decoration:none;padding:12px 24px;border-radius:6px;font-weight:600;display:inline-block;box-shadow:0 1px 3px rgba(0,0,0,0.1);" target="_blank">View Publication Online</a></div>'
            f'<div style="text-align:center;font-size:12px;color:#94a3b8;margin-top:16px;">Automated notification from RBI Source Monitoring System</div>'
            f'</div></body></html>'
        )

        attempted = 0
        sent_count = 0
        failed_count = 0
        item_results: List[NotificationRecipientResult] = []

        for recipient in target_recipients:
            attempted += 1
            success = False
            error_msg: Optional[str] = None

            if self.provider == "email":
                try:
                    self._email_service.send_html_email(
                        recipient=recipient,
                        subject=subject,
                        html_body=html_body,
                        text_body=text_body,
                    )
                    success = True
                    sent_count += 1
                    self.logger.info(
                        "Alert email successfully delivered to %s for table %s ('%s')",
                        recipient,
                        table_num_str or "N/A",
                        source.source_name,
                    )
                except EmailServiceError as exc:
                    error_msg = str(exc)
                    failed_count += 1
                    self.logger.warning(
                        "Failed to deliver alert email to %s: %s", recipient, error_msg
                    )
                except Exception as exc:
                    error_msg = f"Unexpected error: {exc}"
                    failed_count += 1
                    self.logger.warning(
                        "Unexpected error delivering alert email to %s: %s", recipient, error_msg
                    )
            else:
                error_msg = f"Provider '{self.provider}' is not supported."
                failed_count += 1
                self.logger.warning(
                    "Unsupported notification provider '%s' requested.", self.provider
                )

            item_results.append(
                NotificationRecipientResult(
                    recipient=recipient,
                    sent=success,
                    error_message=error_msg,
                )
            )

            if session:
                try:
                    hash_tag = f"SHA-256:{metadata.file_hash.strip().lower()}" if metadata.file_hash else None
                    persisted_err = f"{error_msg} | {hash_tag}" if (error_msg and hash_tag) else (error_msg or hash_tag)
                    log_entry = NotificationLog(
                        source_id=source.id,
                        hbs_table_id=hbs_table.id if hbs_table else None,
                        notification_type=NotificationType.EMAIL,
                        recipient=recipient,
                        subject=subject,
                        sent_at=datetime.now(timezone.utc),
                        delivery_status=DeliveryStatus.SENT
                        if success
                        else DeliveryStatus.FAILED,
                        error_message=persisted_err,
                    )
                    session.add(log_entry)
                    session.flush()
                    session.commit()
                    self.logger.info(
                        "NotificationLog persisted | source_id=%s | hbs_table_id=%s | table_number=%s | recipient=%s | delivery_status=%s",
                        source.id,
                        hbs_table.id if hbs_table else None,
                        table_num_str or "N/A",
                        recipient,
                        "SENT" if success else "FAILED",
                    )
                except Exception as exc:
                    session.rollback()
                    self.logger.warning(
                        "Failed to record NotificationLog in database: %s", exc
                    )

        return NotificationResult(
            attempted=attempted,
            sent=sent_count,
            failed=failed_count,
            items=item_results,
            duplicate_skipped=False,
        )

    def send(self, subject: str, message: str, recipient: str) -> None:
        """Backward-compatible simple notification dispatch."""
        if self.provider != "email":
            self.logger.warning(
                "Unsupported notification provider '%s' requested.", self.provider
            )
            raise NotificationError(f"Unsupported notification provider: {self.provider}")

        try:
            self._email_service.send_email(recipient, subject, message)
        except EmailServiceError as exc:
            raise NotificationError(str(exc)) from exc

    @staticmethod
    def build_consolidated_run_email(
        run_id: str,
        changed_tables: List[dict],
        failed_count: int = 0,
    ) -> tuple[str, str, str]:
        """Build subject, plain-text body, and HTML body for a single consolidated run email."""
        count = len(changed_tables)
        table_nums = [str(item.get("table_number") or "").strip() for item in changed_tables if item.get("table_number")]
        nums_preview = ", ".join(table_nums[:10]) + ("..." if len(table_nums) > 10 else "")
        subject = f"[RBI Source Monitor] New Data Detected in {count} Table{'s' if count != 1 else ''}: {nums_preview}"

        lines = [
            f"Monitoring Run ID: {run_id}",
            f"New Data Detected in {count} table(s):",
            "",
        ]
        html_rows = []
        for idx, item in enumerate(changed_tables, start=1):
            t_num = str(item.get("table_number") or "N/A")
            t_name = str(item.get("table_name") or "")
            pub_title = str(item.get("publication_title") or "")
            rep_period = str(item.get("reporting_period") or "N/A")
            lines.append(f"  {idx}. Table {t_num} - {t_name} | Publication: {pub_title} | Period: {rep_period}")
            html_rows.append(
                f"<tr><td>{idx}</td><td><strong>{t_num}</strong></td><td>{t_name}</td>"
                f"<td>{pub_title}</td><td>{rep_period}</td></tr>"
            )

        if failed_count > 0:
            lines.extend(["", f"Note: {failed_count} table check(s) failed during this run (see monitoring diagnostics)."])

        body = "\n".join(lines)
        failed_html = (
            f"<p style='color:#b45309;font-size:13px;'>Note: {failed_count} table check(s) failed during this run (see monitoring diagnostics).</p>"
            if failed_count > 0
            else ""
        )
        html_body = (
            f"<html><body style='font-family:Segoe UI,Arial,sans-serif;'>"
            f"<h3>RBI Source Monitor – Consolidated Change Alert</h3>"
            f"<p><strong>Monitoring Run ID:</strong> <code>{run_id}</code><br/>"
            f"<strong>Changed Tables:</strong> {count}</p>"
            f"<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;font-size:13px;'>"
            f"<thead><tr><th>#</th><th>Table No.</th><th>Table Name</th><th>Publication</th><th>Reporting Period</th></tr></thead>"
            f"<tbody>{''.join(html_rows)}</tbody></table>"
            f"{failed_html}</body></html>"
        )
        return subject, body, html_body

    def enqueue_consolidated_outbox(
        self,
        session: Session,
        run_id: str,
        changed_tables: List[dict],
        failed_count: int = 0,
        recipients: Optional[List[str]] = None,
    ) -> Optional[Any]:
        """Persist a single NotificationOutbox entry for all deduplicated changed tables in a run."""
        import json
        from database.models import NotificationOutbox

        if not changed_tables:
            return None

        # Deduplicate by table_number while preserving order (never store old SHA-256 values)
        seen_nums: set[str] = set()
        deduped_items: List[dict] = []
        for item in changed_tables:
            t_num = str(item.get("table_number") or "").strip()
            if not t_num or t_num in seen_nums:
                continue
            seen_nums.add(t_num)
            deduped_items.append({
                "table_number": t_num,
                "table_name": str(item.get("table_name") or ""),
                "publication_title": str(item.get("publication_title") or ""),
                "reporting_period": str(item.get("reporting_period") or ""),
            })

        if not deduped_items:
            return None

        existing = session.scalar(
            select(NotificationOutbox).where(NotificationOutbox.monitoring_run_id == str(run_id))
        )
        if existing is not None:
            return existing

        target_recipients = recipients if recipients is not None else self.default_recipients
        recip_str = ", ".join(r.strip() for r in target_recipients if r and r.strip())

        outbox = NotificationOutbox(
            monitoring_run_id=str(run_id),
            changed_tables_json=json.dumps(deduped_items, ensure_ascii=False),
            recipient=recip_str,
            status="PENDING",
            retry_count=0,
            max_retries=3,
            idempotency_key=f"rbi-monitor-run-{run_id}",
            failed_checks_count=int(failed_count or 0),
        )
        session.add(outbox)
        session.flush()
        return outbox

    def dispatch_outbox_entry(
        self,
        session: Session,
        outbox_entry: Any,
    ) -> NotificationResult:
        """Deliver a single NotificationOutbox entry directly via SMTP and update its status safely."""
        import json

        if outbox_entry is None:
            return NotificationResult(attempted=0, sent=0, failed=0, items=[], duplicate_skipped=False)

        if getattr(outbox_entry, "status", None) == "SENT":
            return NotificationResult(attempted=0, sent=0, failed=0, items=[], duplicate_skipped=True)

        recipients = [
            r.strip()
            for r in str(getattr(outbox_entry, "recipient", "") or "").replace(";", ",").split(",")
            if r.strip()
        ] or list(self.default_recipients)

        if not recipients:
            outbox_entry.retry_count = int(getattr(outbox_entry, "retry_count", 0) or 0) + 1
            outbox_entry.status = "FAILED" if outbox_entry.retry_count >= int(getattr(outbox_entry, "max_retries", 3) or 3) else "PENDING"
            outbox_entry.error_summary = "No valid email recipients configured."
            session.flush()
            return NotificationResult(attempted=1, sent=0, failed=1, items=[])

        try:
            changed_tables = json.loads(outbox_entry.changed_tables_json or "[]")
        except Exception:
            changed_tables = []

        subject, body, html_body = self.build_consolidated_run_email(
            run_id=outbox_entry.monitoring_run_id,
            changed_tables=changed_tables,
            failed_count=int(getattr(outbox_entry, "failed_checks_count", 0) or 0),
        )

        try:
            report = self._email_service.send_bulk_email(
                recipients=recipients,
                subject=subject,
                body=body,
                html_body=html_body,
            )
        except EmailServiceError as exc:
            outbox_entry.retry_count = int(getattr(outbox_entry, "retry_count", 0) or 0) + 1
            max_r = int(getattr(outbox_entry, "max_retries", 3) or 3)
            outbox_entry.status = "FAILED" if outbox_entry.retry_count >= max_r else "PENDING"
            outbox_entry.error_summary = (str(exc) or "SMTP email delivery failed.")[:500]
            session.flush()
            items = [NotificationRecipientResult(recipient=r, sent=False, error_message=outbox_entry.error_summary) for r in recipients]
            return NotificationResult(attempted=len(recipients), sent=0, failed=len(recipients), items=items)

        items = [
            NotificationRecipientResult(
                recipient=item.recipient,
                sent=bool(item.success),
                error_message=item.error_message,
            )
            for item in report
        ]
        sent_count = sum(1 for item in items if item.sent)
        failed_count = len(items) - sent_count

        if sent_count > 0 and failed_count == 0:
            outbox_entry.status = "SENT"
            outbox_entry.sent_at = datetime.now(timezone.utc)
            outbox_entry.error_summary = None
            session.flush()
            return NotificationResult(attempted=len(items), sent=sent_count, failed=0, items=items)

        first_err = next((item.error_message for item in items if not item.sent and item.error_message), None)
        outbox_entry.retry_count = int(getattr(outbox_entry, "retry_count", 0) or 0) + 1
        max_r = int(getattr(outbox_entry, "max_retries", 3) or 3)
        outbox_entry.status = "FAILED" if outbox_entry.retry_count >= max_r else "PENDING"
        outbox_entry.error_summary = (first_err or "SMTP email delivery failed.")[:500]
        session.flush()
        return NotificationResult(attempted=len(items), sent=sent_count, failed=failed_count, items=items)

    def retry_pending_outbox(self, session: Session, max_items: int = 10) -> List[NotificationResult]:
        """Retry PENDING NotificationOutbox entries without re-acquiring documents."""
        from database.models import NotificationOutbox

        pending = session.scalars(
            select(NotificationOutbox)
            .where(NotificationOutbox.status == "PENDING")
            .order_by(NotificationOutbox.created_at.asc())
            .limit(max_items)
        ).all()
        results = []
        for entry in pending:
            if int(entry.retry_count or 0) < int(entry.max_retries or 3):
                results.append(self.dispatch_outbox_entry(session, entry))
            else:
                entry.status = "FAILED"
                session.flush()
        return results


__all__ = [
    "NotificationService",
    "NotificationResult",
    "NotificationRecipientResult",
    "determine_change_type",
]
