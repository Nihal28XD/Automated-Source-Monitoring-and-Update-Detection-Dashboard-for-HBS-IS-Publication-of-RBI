"""Tests for Table 072 source consistency and NHB State Level publication discovery."""

from __future__ import annotations

import hashlib
import json
import uuid
from unittest.mock import MagicMock

import fitz
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import filter_and_validate_candidates, rank_and_select_latest_candidate
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def test_update_table_configuration_relinks_shared_source_without_mutating_siblings(db_session: Session) -> None:
    """Editing organization/website_url on a shared-source table must re-link to a dedicated Source, never leaving RBI."""
    suffix = uuid.uuid4().hex[:6]
    rbi_src = Source(
        source_name=f"Reserve Bank of India ({suffix})",
        organization="RBI",
        source_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_name="RBI Pub",
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.HTML,
        active=True,
    )
    db_session.add(rbi_src)
    db_session.flush()

    sibling = HBSTable(
        table_number=f"071_{suffix}",
        table_name="RBI Sibling Table",
        organization="RBI",
        website_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_title="RBI Pub",
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.HTML,
        active=True,
        source_id=rbi_src.id,
    )
    t072 = HBSTable(
        table_number=f"072_{suffix}",
        table_name="State-wise Area of Total Fruits",
        organization="RBI",
        website_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_title="RBI Pub",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        active=True,
        source_id=rbi_src.id,
        current_hash="e" * 64,
    )
    db_session.add_all([sibling, t072])
    db_session.commit()

    ok = DashboardService.update_table_configuration(
        session=db_session,
        table_id=t072.id,
        table_name=t072.table_name,
        organization="National Horticulture Board (NHB)",
        website_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
        monitoring_endpoint_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
        publication_title="Area and production of horticulture crops",
        publication_target="Area and production of horticulture crops",
        publication_section="State Level",
        publication_keywords="horticulture crops, Advance Estimates, Final",
        publication_exclude_keywords="All India",
        publication_type="AUTO",
        frequency="ANNUAL",
        access_method="AUTO",
        active=True,
    )
    assert ok is True
    db_session.commit()
    db_session.refresh(t072)
    db_session.refresh(rbi_src)

    # Sibling RBI source is untouched
    assert rbi_src.organization == "RBI"
    assert rbi_src.source_url == "https://www.rbi.org.in/Scripts/AnnualPublications.aspx"
    # Table 072 is re-linked to NHB Source and baseline is preserved
    assert t072.source_id != rbi_src.id
    assert t072.organization == "National Horticulture Board (NHB)"
    assert t072.source.organization == "National Horticulture Board (NHB)"
    assert t072.source.source_url == "https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12"
    assert t072.current_hash == "e" * 64


def test_monitoring_run_displays_table_organization_never_substitutes_rbi(db_session: Session) -> None:
    """MonitoringRun results_summary_json must display Table 072's saved organization, not a stale Source."""
    suffix = uuid.uuid4().hex[:6]
    nhb_src = Source(
        source_name=f"National Horticulture Board (NHB) {suffix}",
        organization="National Horticulture Board (NHB)",
        source_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
        publication_name="Area and production of horticulture crops",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add(nhb_src)
    db_session.flush()

    tbl = HBSTable(
        table_number=f"072M_{suffix}",
        table_name="State-wise Area of Total Fruits",
        organization="National Horticulture Board (NHB)",
        website_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
        monitoring_endpoint_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
        publication_title="Area and production of horticulture crops",
        publication_target="Area and production of horticulture crops",
        publication_section="State Level",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        active=True,
        source_id=nhb_src.id,
        current_hash="f" * 64,
    )
    db_session.add(tbl)
    db_session.commit()

    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "Area and production of horticulture crops for 2018-19 State Level Fruits")
    pdf_bytes = doc.tobytes()
    doc.close()

    svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(spec=NotificationService),
    )
    # Mock SourceAccessManager to return the NHB PDF
    from scrapers.base_scraper import PublicationMetadata
    from scrapers.source_access import SourceAccessResult

    svc._source_access_manager.access_source = MagicMock(  # type: ignore[method-assign]
        return_value=SourceAccessResult(
            metadata=PublicationMetadata(
                source_name="National Horticulture Board (NHB)",
                publication_title="Area and production of horticulture crops for 2018 - 19 (3rd Advance Estimates)",
                publication_url="https://nhb.gov.in/Statistics.aspx?Type=State&menu.Menu=12",
                document_url="https://nhb.gov.in/statistics/State_Level/2018-19%20(3rd%20Adv.Est_.)%20-%20Website.pdf",
                content_type="application/pdf",
                http_status=200,
                file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
                file_size=len(pdf_bytes),
            ),
            raw_content=pdf_bytes,
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        )
    )

    run_id = f"test-072-{suffix}"
    results = svc.run(force_all=False, table_ids=[tbl.id], run_id=run_id, bypass_lock=True)
    assert len(results) == 1
    assert results[0].organization == "National Horticulture Board (NHB)"

    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    entries = json.loads(m_run.results_summary_json)
    assert entries[0]["organization"] == "National Horticulture Board (NHB)"
    assert "RBI" not in entries[0]["organization"]


def test_nhb_state_level_candidate_matching_excludes_all_india() -> None:
    """NHB State Level candidate matching rejects All India and selects latest State Level edition."""
    candidates = [
        {
            "title": "Area and Production of Horticulture Crops - All India : 2016-17 to 2017-18",
            "url": "https://nhb.gov.in/statistics/State_Level/area_prod20161718.pdf",
        },
        {
            "title": "Area and production of horticulture crops for 2017 - 18 (Final)",
            "url": "https://nhb.gov.in/statistics/State_Level/2017-18-(Final).pdf",
        },
        {
            "title": "Area and production of horticulture crops for 2018 - 19 (3rd Advance Estimates)",
            "url": "https://nhb.gov.in/statistics/State_Level/2018-19%20(3rd%20Adv.Est_.)%20-%20Website.pdf",
        },
    ]
    accepted, _rejected = filter_and_validate_candidates(
        candidates,
        publication_target="Area and production of horticulture crops",
        publication_keywords="horticulture crops, Advance Estimates, Final",
        publication_exclude_keywords="All India",
    )
    assert all("All India" not in c["title"] for c in accepted)
    chosen = rank_and_select_latest_candidate(accepted, publication_target="Area and production of horticulture crops")
    assert chosen is not None
    assert "2018" in chosen["title"] and "3rd Advance Estimates" in chosen["title"]
