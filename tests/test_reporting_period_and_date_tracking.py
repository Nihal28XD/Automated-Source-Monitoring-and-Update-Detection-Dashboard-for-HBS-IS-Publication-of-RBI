"""Tests for reporting period and source publication upload/update date tracking."""

from __future__ import annotations

import io
from datetime import datetime, timezone
import openpyxl
import pytest

from services.publication_date_service import PublicationDateService


def _create_excel_with_sheet(sheet_name: str, header_text: str = "") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    if header_text:
        ws.append([header_text])
        ws.append(["Category", "Amount"])
        ws.append(["Total", 5000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_extract_publication_dates_api_priority() -> None:
    """Official API JSON metadata must take highest priority (0.95 confidence)."""
    api_json = {
        "published_at": "2025-10-15T10:30:00Z",
        "updated_at": "2025-10-20T12:00:00Z",
    }
    http_headers = {"Last-Modified": "Mon, 01 Sep 2025 00:00:00 GMT"}

    res = PublicationDateService.extract_publication_dates(
        json_data=api_json,
        http_headers=http_headers,
    )

    assert res.date_type == "API_TIMESTAMP"
    assert res.confidence == 0.95
    assert res.published_at == datetime(2025, 10, 15, 10, 30, tzinfo=timezone.utc)
    assert res.last_updated_at == datetime(2025, 10, 20, 12, 0, tzinfo=timezone.utc)
    assert "published_at" in res.evidence


def test_extract_publication_dates_http_last_modified() -> None:
    """HTTP Last-Modified header should be parsed when API JSON is absent."""
    headers = {"Last-Modified": "Wed, 21 Oct 2025 07:28:00 GMT"}

    res = PublicationDateService.extract_publication_dates(http_headers=headers)

    assert res.date_type == "HTTP_LAST_MODIFIED"
    assert res.confidence == 0.88
    assert res.last_updated_at == datetime(2025, 10, 21, 7, 28, tzinfo=timezone.utc)
    assert "21 Oct 2025" in res.display_date


def test_extract_publication_dates_fallback_unavailable() -> None:
    """When no provenance dates exist, strictly return UNAVAILABLE without fabricating dates."""
    res = PublicationDateService.extract_publication_dates()

    assert res.date_type == "UNAVAILABLE"
    assert res.confidence == 0.0
    assert res.published_at is None
    assert res.last_updated_at is None
    assert res.evidence == "Upload date unavailable"
    assert res.display_date == "Upload date unavailable"


def test_reporting_period_excel_priority_over_title() -> None:
    """Document content (sheet name / header) takes priority over publication title/URL."""
    # Excel workbook has sheet 'GSVA_2024-25'
    excel_bytes = _create_excel_with_sheet("GSVA_2024-25", "State Domestic Product")
    stale_title = "Handbook of Statistics 2021-22"

    period = PublicationDateService.determine_reporting_period(
        file_bytes=excel_bytes,
        file_type="EXCEL",
        publication_title=stale_title,
        document_url="https://source.gov.in/report_2021.xlsx",
    )

    # Must extract 2024-25 from document content, not 2021-22 from title
    assert period == "2024-25"


def test_reporting_period_from_excel_header_row() -> None:
    """Extract reporting period from the header rows inside the worksheet."""
    excel_bytes = _create_excel_with_sheet(
        "DataSheet",
        "Estimates of Gross State Value Added for the Period 2023-24 (FRE)",
    )

    period = PublicationDateService.determine_reporting_period(
        file_bytes=excel_bytes,
        file_type="EXCEL",
    )

    assert period == "2023-24"


def test_reporting_period_patterns() -> None:
    """Test standard reporting period regex extractions."""
    # FY Dash
    assert PublicationDateService.extract_reporting_period_from_text("Ladakh GSVA 2024-25") == "2024-25"
    assert PublicationDateService.extract_reporting_period_from_text("Ladakh GSVA 2023-2024") == "2023-24"

    # FY Prefix
    assert PublicationDateService.extract_reporting_period_from_text("Annual Accounts FY 2024-25") == "2024-25"
    assert PublicationDateService.extract_reporting_period_from_text("Budget Summary FY 2025") == "FY 2025"

    # Quarter
    assert PublicationDateService.extract_reporting_period_from_text("Quarterly Review Q1 2024-25") == "Q1 2024-25"
    assert PublicationDateService.extract_reporting_period_from_text("Quarter 3 FY 2023-24") == "QUARTER 3 2023-24"

    # Month + Year
    assert PublicationDateService.extract_reporting_period_from_text("Inflation Bulletin January 2026") == "January 2026"
    assert PublicationDateService.extract_reporting_period_from_text("Statistical Supplement Oct 2025") == "Oct 2025"


def test_portal_metadata_priority_over_title() -> None:
    """Portal metadata period takes priority over generic title."""
    period = PublicationDateService.determine_reporting_period(
        publication_title="Monthly Economic Bulletin",
        portal_period="January 2026",
    )
    assert period == "January 2026"
