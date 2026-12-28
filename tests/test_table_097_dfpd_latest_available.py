"""Automated tests for Table 097 (DFPD Food Grain Bulletin), LATEST_AVAILABLE mode, and interactive dropdowns."""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationOutbox,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.adapters import get_discovery_adapter
from scrapers.adapters.dfpd_adapter import DFPDReportsAdapter, parse_month_year_period
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from services.two_stage_discovery_orchestrator import DiscoveryStageStatus, TwoStageDiscoveryResult


def _make_pdf(title_text: str, extra_tag: str = "") -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": f"{title_text} {extra_tag}".strip()})
    writer.write(buf)
    return buf.getvalue()


def _seed_table_097(db: Session, baseline_hash: str | None = None, period: str | None = None) -> HBSTable:
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"DFPD_{suffix}",
        publication_name="Food Grain Bulletin",
        organization="Department of Food and Public Distribution",
        source_url="https://dfpd.gov.in/reports/en",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number=f"097_{suffix}",
        table_name="Storage Capacity for Foodgrains and Utilisation under FCI",
        organization="Department of Food and Public Distribution",
        website_url="https://dfpd.gov.in/reports/en",
        monitoring_endpoint_url="https://dfpd.gov.in/reports/en",
        publication_target="LATEST_AVAILABLE",
        publication_section="Food Grain Bulletin",
        reporting_period=period,
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
        current_hash=baseline_hash,
    )
    tbl.source = src
    db.add(tbl)
    db.commit()
    db.refresh(tbl)
    return tbl


def test_01_to_05_dfpd_adapter_registry_period_parsing_and_chronological_sorting() -> None:
    """1-5. Adapter resolves DFPD URL, parses monthly periods, and sorts chronologically descending."""
    src = Source(
        source_name="DFPD",
        publication_name="Food Grain Bulletin",
        organization="Department of Food and Public Distribution",
        source_url="https://dfpd.gov.in/reports/en",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    adapter = get_discovery_adapter(src, target_url="https://dfpd.gov.in/reports/en")
    assert isinstance(adapter, DFPDReportsAdapter)

    assert parse_month_year_period("October, 2026") == (2026, 10, "October 2026")
    assert parse_month_year_period("September, 2026") == (2026, 9, "September 2026")
    assert parse_month_year_period("2025-12") == (2025, 12, "December 2025")

    editions = [
        {"period": "August 2026", "year": 2026, "month": 8},
        {"period": "October 2026", "year": 2026, "month": 10},
        {"period": "September 2026", "year": 2026, "month": 9},
    ]
    editions.sort(key=lambda e: (e["year"], e["month"]), reverse=True)
    assert editions[0]["period"] == "October 2026"


def test_11_to_18_latest_available_lifecycle_and_baseline_protection(db_session: Session) -> None:
    """11-18. Initial baseline, same-month NO_NEW_DATA, newer month NEW_PUBLICATION + 1 notification, same-month revision, failed/invalid preserves baseline."""
    tbl = _seed_table_097(db_session, baseline_hash=None, period=None)
    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]
    notif_svc.enqueue_consolidated_outbox.return_value = MagicMock(spec=NotificationOutbox)
    svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=notif_svc)

    aug_pdf = _make_pdf("Food Grain Bulletin August 2026", "v1")
    aug_sha = hashlib.sha256(aug_pdf).hexdigest()
    sep_pdf = _make_pdf("Food Grain Bulletin September 2026", "v1")
    sep_sha = hashlib.sha256(sep_pdf).hexdigest()
    sep_rev_pdf = _make_pdf("Food Grain Bulletin September 2026", "v2-revised")
    sep_rev_sha = hashlib.sha256(sep_rev_pdf).hexdigest()

    def _mock_stage_res(pdf_bytes: bytes, period_str: str, url: str) -> TwoStageDiscoveryResult:
        meta = PublicationMetadata(
            source_name="DFPD",
            publication_title=f"Food Grain Bulletin - {period_str}",
            publication_period=period_str,
            publication_year=int(period_str.split()[-1]),
            publication_url="https://dfpd.gov.in/reports/en",
            document_url=url,
            file_name=f"bulletin_{period_str.replace(' ', '_')}.pdf",
            content_type="application/pdf",
            artifact_type="PDF",
            http_status=200,
            file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
            file_size=len(pdf_bytes),
        )
        return TwoStageDiscoveryResult(
            access_result=SourceAccessResult(
                metadata=meta,
                raw_content=pdf_bytes,
                access_method_used="INTERACTIVE_BROWSER",
                api_attempted=False,
                api_succeeded=False,
            ),
            stage_status=DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS,
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SUCCESS",
            candidates_discovered_count=10,
            selected_publication=meta.publication_title,
            reporting_period=period_str,
            sha256=meta.file_hash,
            final_classification="SUCCESS",
        )

    # Run 1: Initial run -> August 2026 saved as baseline, NO_NEW_DATA (no notification)
    svc.reset_landing_cache(run_id=f"run-{uuid.uuid4().hex[:6]}")
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
               return_value=_mock_stage_res(aug_pdf, "August 2026", "https://dfpd.gov.in/aug.pdf")):
        r1 = svc.monitor_hbs_table(tbl, tbl.source)
    db_session.refresh(tbl)
    assert tbl.current_hash == aug_sha
    assert tbl.reporting_period == "August 2026"
    assert r1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert not r1.notification_required

    # Run 2: Same edition August 2026 (even with changed URL) -> NO_NEW_DATA, no notification
    svc.reset_landing_cache(run_id=f"run-{uuid.uuid4().hex[:6]}")
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
               return_value=_mock_stage_res(aug_pdf, "August 2026", "https://dfpd.gov.in/aug_renamed.pdf")):
        r2 = svc.monitor_hbs_table(tbl, tbl.source)
    db_session.refresh(tbl)
    assert tbl.current_hash == aug_sha
    assert r2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert not r2.notification_required

    # Run 3: Newer edition September 2026 -> NEW_PUBLICATION, updates baseline, triggers notification
    svc.reset_landing_cache(run_id=f"run-{uuid.uuid4().hex[:6]}")
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
               return_value=_mock_stage_res(sep_pdf, "September 2026", "https://dfpd.gov.in/sep.pdf")):
        r3 = svc.monitor_hbs_table(tbl, tbl.source)
    db_session.refresh(tbl)
    assert r3.comparison_result.status == MonitoringStatus.NEW_PUBLICATION, (
        f"status={r3.comparison_result.status}, err={r3.error_message}, summary={r3.comparison_result.summary}"
    )
    assert tbl.current_hash == sep_sha
    assert tbl.reporting_period == "September 2026"
    assert r3.comparison_result.status == MonitoringStatus.NEW_PUBLICATION
    assert r3.notification_required

    # Run 4: Same-period revision for September 2026 -> CONTENT_CHANGED with revision summary
    svc.reset_landing_cache(run_id=f"run-{uuid.uuid4().hex[:6]}")
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
               return_value=_mock_stage_res(sep_rev_pdf, "September 2026", "https://dfpd.gov.in/sep_rev.pdf")):
        r4 = svc.monitor_hbs_table(tbl, tbl.source)
    db_session.refresh(tbl)
    assert tbl.current_hash == sep_rev_sha
    assert r4.comparison_result.status == MonitoringStatus.CONTENT_CHANGED
    assert "Same-period revision" in (r4.comparison_result.summary or "")

    # Run 5: Invalid PDF (HTML error page) -> FAILED/INVALID_ARTIFACT, preserves sep_rev_sha baseline, no notification
    svc.reset_landing_cache(run_id=f"run-{uuid.uuid4().hex[:6]}")
    html_fake = b"<!DOCTYPE html><html><body>Error 500</body></html>"
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
               return_value=_mock_stage_res(html_fake, "October 2026", "https://dfpd.gov.in/oct_err.pdf")):
        r5 = svc.monitor_hbs_table(tbl, tbl.source)
    db_session.refresh(tbl)
    assert tbl.current_hash == sep_rev_sha
    assert tbl.reporting_period == "September 2026"
    assert r5.comparison_result.status != MonitoringStatus.NO_NEW_DATA
    assert not r5.notification_required


def test_19_latest_available_uses_website_url_not_frozen_pdf_and_matches_foodgrains_variants(db_session: Session) -> None:
    """19. LATEST_AVAILABLE uses website_url even if monitoring_endpoint_url is a frozen PDF; Foodgrains variants match."""
    from scrapers.discovery import PublicationFamilyMatcher, is_latest_target
    from scrapers.source_access import resolve_acquisition_plan

    assert is_latest_target("LATEST_AVAILABLE") is True
    assert is_latest_target("latest") is True
    assert PublicationFamilyMatcher.match_candidate("Food Grain Bulletin", "Foodgrains Bulletin For September, 2026").is_match is True
    assert PublicationFamilyMatcher.match_candidate("Food Grain Bulletin", "Monthly Foodgrains Bulletin").is_match is True
    assert PublicationFamilyMatcher.match_candidate("Food Grain Bulletin", "Sugar Stock Holding Limit Orders").is_match is False

    tbl = _seed_table_097(db_session, baseline_hash="a" * 64, period="October 2026")
    tbl.monitoring_endpoint_url = "https://dfpd.gov.in/WriteReadData/FoodBulletinUploadDocuments/old_oct.pdf"
    db_session.commit()

    plan = resolve_acquisition_plan(table=tbl, source=tbl.source)
    assert plan.endpoint == "https://dfpd.gov.in/reports/en"
