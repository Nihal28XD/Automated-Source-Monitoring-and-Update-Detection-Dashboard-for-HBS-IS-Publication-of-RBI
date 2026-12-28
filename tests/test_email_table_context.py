"""Test suite verifying table-specific email notification context and auditing.

Covers:
1. Table 002 UPDATED -> email subject and body contain Table 002 number, name, and exact endpoint.
2. Table 003 UPDATED -> email subject and body contain Table 003 number, name, and exact endpoint.
3. Multi-table isolation -> Table 002 and Table 003 sharing same Source domain generate correctly differentiated notifications.
4. New publication edition -> Change Type = NEW PUBLICATION EDITION.
5. Same publication but changed hash -> Change Type = PUBLICATION FILE REVISED.
6. SOURCE_UNAVAILABLE -> No notification email sent.
7. NO_NEW_DATA -> No notification email sent.
8. Email auditing completeness -> Contains table number, name, source, endpoint, title, date, URL, previous hash, current hash, detected time, access method.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from database.models import (
    DeliveryStatus,
    HBSTable,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from email_notifications.email_service import EmailService
from scrapers.base_scraper import PublicationMetadata
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService, determine_change_type


# ─── Fixtures ───


@pytest.fixture
def shared_census_source(db_session: Session) -> Source:
    """Create a shared organizational Source for testing multi-table isolation."""
    src = Source(
        source_name="Census India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        publication_name="Census Publications Hub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()
    return src


@pytest.fixture
def table_002(db_session: Session, shared_census_source: Source) -> HBSTable:
    """Create Table 002 under the shared Census source."""
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=shared_census_source.id,
        publication_name="SRS Bulletin",
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()
    return tbl


@pytest.fixture
def table_003(db_session: Session, shared_census_source: Source) -> HBSTable:
    """Create Table 003 under the shared Census source."""
    tbl = HBSTable(
        table_number="003",
        table_name="State-wise Death Rate",
        source_id=shared_census_source.id,
        publication_name="SRS Death Bulletin",
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT_Death",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()
    return tbl


# ─── 1. Table 002 UPDATED Notification Context ───


def test_table_002_updated_notification_context(
    db_session: Session, shared_census_source: Source, table_002: HBSTable
) -> None:
    """Scenario 1: Table 002 UPDATED generates an email identifying Table 002 and its exact endpoint."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    prev_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin 2022",
        publication_period="2022",
        publication_url="https://censusindia.gov.in/srs/2022.pdf",
        file_hash="1111111111111111111111111111111111111111111111111111111111111111",
    )
    curr_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin 2023",
        publication_period="2023",
        publication_date=datetime(2026, 8, 15, tzinfo=timezone.utc),
        publication_url="https://censusindia.gov.in/srs/2023.pdf",
        file_hash="2222222222222222222222222222222222222222222222222222222222222222",
        file_name="2023.pdf",
    )
    comp_result = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title", "file_hash"],
        old_values={"publication_title": "SRS Bulletin 2022"},
        new_values={"publication_title": "SRS Bulletin 2023"},
        summary="New publication edition detected: SRS Bulletin 2023",
        timestamp=datetime.now(timezone.utc),
    )

    res = notif_svc.send_publication_alert(
        source=shared_census_source,
        metadata=curr_meta,
        hbs_table=table_002,
        previous_metadata=prev_meta,
        comparison_result=comp_result,
        access_method_used="PDF",
        session=db_session,
    )

    assert res.sent == 1
    assert mock_email.send_html_email.called
    call_args = mock_email.send_html_email.call_args[1]

    subject = call_args["subject"]
    html_body = call_args["html_body"]
    text_body = call_args["text_body"]

    # Assert subject contains exact table number and table name
    assert "Table 002" in subject
    assert "State-wise Birth Rate" in subject

    # Assert body contains table number, name, and exact monitoring endpoint
    assert "002" in text_body
    assert "State-wise Birth Rate" in text_body
    assert "https://censusindia.gov.in/census.website/data/SRSALT" in text_body
    assert "https://censusindia.gov.in/census.website/data/SRSALT" in html_body
    assert "SRS Bulletin 2023" in text_body


# ─── 2. Table 003 UPDATED Notification Context ───


def test_table_003_updated_notification_context(
    db_session: Session, shared_census_source: Source, table_003: HBSTable
) -> None:
    """Scenario 2: Table 003 UPDATED generates an email identifying Table 003 and its exact endpoint."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    prev_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Death Bulletin 2022",
        publication_url="https://censusindia.gov.in/srs_death/2022.pdf",
        file_hash="3333333333333333333333333333333333333333333333333333333333333333",
    )
    curr_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Death Bulletin 2023",
        publication_date=datetime(2026, 8, 15, tzinfo=timezone.utc),
        publication_url="https://censusindia.gov.in/srs_death/2023.pdf",
        file_hash="4444444444444444444444444444444444444444444444444444444444444444",
        file_name="death_2023.pdf",
    )
    comp_result = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title", "file_hash"],
        old_values={"publication_title": "SRS Death Bulletin 2022"},
        new_values={"publication_title": "SRS Death Bulletin 2023"},
        summary="New publication edition detected: SRS Death Bulletin 2023",
        timestamp=datetime.now(timezone.utc),
    )

    res = notif_svc.send_publication_alert(
        source=shared_census_source,
        metadata=curr_meta,
        hbs_table=table_003,
        previous_metadata=prev_meta,
        comparison_result=comp_result,
        access_method_used="PDF",
        session=db_session,
    )

    assert res.sent == 1
    assert mock_email.send_html_email.called
    call_args = mock_email.send_html_email.call_args[1]

    subject = call_args["subject"]
    text_body = call_args["text_body"]
    html_body = call_args["html_body"]

    assert "Table 003" in subject
    assert "State-wise Death Rate" in subject
    assert "003" in text_body
    assert "State-wise Death Rate" in text_body
    assert "https://censusindia.gov.in/census.website/data/SRSALT_Death" in text_body
    assert "https://censusindia.gov.in/census.website/data/SRSALT_Death" in html_body


# ─── 3. Multi-Table Isolation under Shared Source ───


def test_multi_table_isolation_under_shared_source(
    db_session: Session, shared_census_source: Source, table_002: HBSTable, table_003: HBSTable
) -> None:
    """Scenario 3: Table 002 and Table 003 under same Source generate distinct notifications without cross-contamination."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    # Trigger alert for Table 002
    meta_002 = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin 2023",
        publication_url="https://censusindia.gov.in/srs/2023.pdf",
        file_hash="hash_002",
    )
    comp_002 = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title"],
        old_values={},
        new_values={},
        summary="Table 002 updated",
        timestamp=datetime.now(timezone.utc),
    )
    res1 = notif_svc.send_publication_alert(
        source=shared_census_source,
        metadata=meta_002,
        hbs_table=table_002,
        comparison_result=comp_002,
        session=db_session,
    )
    assert res1.sent == 1

    # Trigger alert for Table 003 with same title
    meta_003 = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin 2023",
        publication_url="https://censusindia.gov.in/srs_death/2023.pdf",
        file_hash="hash_003",
    )
    comp_003 = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title"],
        old_values={},
        new_values={},
        summary="Table 003 updated",
        timestamp=datetime.now(timezone.utc),
    )
    res2 = notif_svc.send_publication_alert(
        source=shared_census_source,
        metadata=meta_003,
        hbs_table=table_003,
        comparison_result=comp_003,
        session=db_session,
    )
    # Table 003 must NOT be suppressed as duplicate of Table 002!
    assert res2.sent == 1
    assert res2.duplicate_skipped is False


# ─── 4. Change Type: NEW PUBLICATION EDITION ───


def test_change_type_new_publication_edition() -> None:
    """Scenario 4: When title, period, or date changes, change type is classified as NEW PUBLICATION EDITION."""
    prev_meta = PublicationMetadata(
        source_name="Census",
        publication_title="Abridged Life Tables 2019-2023",
        publication_period="2019-2023",
        file_hash="hash_a",
    )
    curr_meta = PublicationMetadata(
        source_name="Census",
        publication_title="Abridged Life Tables 2020-2024",
        publication_period="2020-2024",
        file_hash="hash_b",
    )
    comp_result = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title", "publication_period", "file_hash"],
        old_values={"publication_title": "Abridged Life Tables 2019-2023"},
        new_values={"publication_title": "Abridged Life Tables 2020-2024"},
        summary="New edition",
        timestamp=datetime.now(timezone.utc),
    )

    change_type = determine_change_type(comp_result, prev_meta, curr_meta)
    assert change_type == "NEW PUBLICATION EDITION"


# ─── 5. Change Type: PUBLICATION FILE REVISED ───


def test_change_type_publication_file_revised() -> None:
    """Scenario 5: When only file hash changes for the same publication, change type is classified as PUBLICATION FILE REVISED."""
    prev_meta = PublicationMetadata(
        source_name="Census",
        publication_title="SRS Bulletin 2023",
        file_hash="original_file_hash_111",
    )
    curr_meta = PublicationMetadata(
        source_name="Census",
        publication_title="SRS Bulletin 2023",
        file_hash="revised_file_hash_222",
    )
    comp_result = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["file_hash"],
        old_values={"file_hash": "original_file_hash_111"},
        new_values={"file_hash": "revised_file_hash_222"},
        summary="Hash changed",
        timestamp=datetime.now(timezone.utc),
    )

    change_type = determine_change_type(comp_result, prev_meta, curr_meta)
    assert change_type == "PUBLICATION FILE REVISED"


# ─── 6. SOURCE_UNAVAILABLE Suppresses Email ───


def test_source_unavailable_suppresses_email(
    db_session: Session, shared_census_source: Source, table_002: HBSTable
) -> None:
    """Scenario 6: Fetch failure (SOURCE_UNAVAILABLE) preserves baseline and never dispatches update alert email."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    comp_result = ComparisonResult(
        status=MonitoringStatus.SOURCE_UNAVAILABLE,
        changed_fields=[],
        old_values={},
        new_values={},
        summary="Server returned HTTP 500 Internal Server Error",
        timestamp=datetime.now(timezone.utc),
    )

    # In MonitorService, _should_notify returns False for SOURCE_UNAVAILABLE
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    should_send = monitor_svc._should_notify(comp_result)
    assert should_send is False

    sent = monitor_svc.process_notification(
        source=shared_census_source,
        comparison_result=comp_result,
        hbs_table=table_002,
    )
    assert sent is False
    assert not mock_email.send_html_email.called


# ─── 7. NO_NEW_DATA Suppresses Email ───


def test_no_new_data_suppresses_email(
    db_session: Session, shared_census_source: Source, table_002: HBSTable
) -> None:
    """Scenario 7: NO_NEW_DATA (matching baseline) never dispatches an update alert email."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    comp_result = ComparisonResult(
        status=MonitoringStatus.NO_NEW_DATA,
        changed_fields=[],
        old_values={},
        new_values={},
        summary="No changes detected in monitored publication metadata.",
        timestamp=datetime.now(timezone.utc),
    )

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    should_send = monitor_svc._should_notify(comp_result)
    assert should_send is False

    sent = monitor_svc.process_notification(
        source=shared_census_source,
        comparison_result=comp_result,
        hbs_table=table_002,
    )
    assert sent is False
    assert not mock_email.send_html_email.called


# ─── 8. Complete Email Content Auditing ───


def test_complete_email_content_auditing(
    db_session: Session, shared_census_source: Source, table_002: HBSTable
) -> None:
    """Scenario 8: Verification that email contains all mandated audit fields with full 64-char hashes."""
    mock_email = MagicMock(spec=EmailService)
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["officer@rbi.org.in"])

    prev_hash_64 = "a" * 64
    curr_hash_64 = "b" * 64

    prev_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin Vol 57",
        publication_period="2022-2023",
        file_hash=prev_hash_64,
    )
    curr_meta = PublicationMetadata(
        source_name="Census India",
        publication_title="SRS Bulletin Vol 58",
        publication_period="2023-2024",
        publication_date=datetime(2026, 8, 15, tzinfo=timezone.utc),
        publication_url="https://censusindia.gov.in/srs/vol58.pdf",
        file_hash=curr_hash_64,
        file_name="vol58.pdf",
    )
    comp_result = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["publication_title", "publication_period", "file_hash"],
        old_values={"publication_title": "SRS Bulletin Vol 57"},
        new_values={"publication_title": "SRS Bulletin Vol 58"},
        summary="New publication edition detected",
        timestamp=datetime.now(timezone.utc),
    )

    res = notif_svc.send_publication_alert(
        source=shared_census_source,
        metadata=curr_meta,
        hbs_table=table_002,
        previous_metadata=prev_meta,
        comparison_result=comp_result,
        access_method_used="PDF",
        session=db_session,
    )

    assert res.sent == 1
    call_args = mock_email.send_html_email.call_args[1]
    text_body = call_args["text_body"]
    html_body = call_args["html_body"]

    # Verify all mandated sections & fields
    assert "Table Number: 002" in text_body
    assert "Table Name: State-wise Birth Rate" in text_body
    assert "Organization: Office of the Registrar General & Census Commissioner" in text_body
    assert "Source Name: Census India" in text_body
    assert "Monitoring Endpoint: https://censusindia.gov.in/census.website/data/SRSALT" in text_body
    assert "Publication Title: SRS Bulletin Vol 58" in text_body
    assert "Publication Period: 2023-2024" in text_body
    assert "Publication Date: 2026-08-15" in text_body
    assert "Publication URL: https://censusindia.gov.in/srs/vol58.pdf" in text_body
    assert "File Name: vol58.pdf" in text_body
    assert "Change Type: NEW PUBLICATION EDITION" in text_body
    assert f"Previous SHA-256: {prev_hash_64}" in text_body
    assert f"Current SHA-256: {curr_hash_64}" in text_body
    assert "Access Method Used: PDF" in text_body
    assert "View Publication Online: https://censusindia.gov.in/srs/vol58.pdf" in text_body

    # Check HTML representation has full hashes in monospace
    assert prev_hash_64 in html_body
    assert curr_hash_64 in html_body
    assert "View Publication Online" in html_body

