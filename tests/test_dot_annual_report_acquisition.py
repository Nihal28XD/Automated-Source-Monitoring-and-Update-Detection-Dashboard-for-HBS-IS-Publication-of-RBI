"""Deterministic regression tests for DoT Annual Report & generic SPA pagination + detail-page acquisition."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringState, Source, UpdateFrequency
from scrapers.discovery import PublicationFamilyMatcher
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.onboarding_service import OnboardingService


VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_PDF_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def test_dot_annual_report_title_variations_and_edition_ranking():
    assert PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "Annual Report of DoT 2025-26",
        "https://www.dot.gov.in/documents/reports/annual-report-of-dot-2025-26",
    ).is_match is True

    assert PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "DoT Annual Report 2024-2025",
        "https://www.dot.gov.in/static/uploads/2025/05/ar.pdf",
    ).is_match is True

    # Reject unrelated DoT documents
    assert PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "5G BTS status as on 31-Nov-2026",
        "https://www.dot.gov.in/static/uploads/2026/12/5g.pdf",
    ).is_match is False

    # Older edition appearing before newer edition -> newer must win
    editions = [
        {"title": "Annual Report of DoT 2023-24", "url": "https://www.dot.gov.in/ar23.pdf", "confidence_score": 0.95},
        {"title": "Annual Report of DoT 2025-26", "url": "https://www.dot.gov.in/ar25.pdf", "confidence_score": 0.88},
        {"title": "Annual Report of DoT 2024-25", "url": "https://www.dot.gov.in/ar24.pdf", "confidence_score": 0.90},
    ]
    sel, ranked = PublicationFamilyMatcher.sort_and_select_editions(editions)
    assert sel is not None
    assert "2025-26" in sel["title"]
    assert sel["extracted_year"] == 2026


def test_interactive_browser_detects_detail_page_link_and_skips_unrelated_pdfs():
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess-dot-detail-1",
        initial_url="https://www.dot.gov.in/documents?page=1",
        target_publication="Annual Report of DoT",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://www.dot.gov.in/documents?page=1",
        page_title="Documents | DoT",
        resolve_dns=False,
    )
    mgr._sessions[sess.session_id] = sess

    fake_worker = MagicMock()
    fake_worker.is_alive.return_value = True
    fake_worker.browser_crashed = False
    fake_worker.page_closed_unexpectedly = False
    fake_worker.submit.return_value = {
        "closed": False,
        "crashed": False,
        "elements": [
            {
                "href": "https://www.dot.gov.in/static/uploads/2026/12/5g.pdf",
                "text": "VIEW",
                "title": "",
                "aria": "View 5G BTS status as on 31-Nov-2026",
                "parent_text": "5G BTS status as on 31-Nov-2026 01.12.2026 VIEW",
            },
            {
                "href": "/documents/reports/annual-report-of-dot-2025-26-cTN0EjNtQWa?pageTitle=Annual-Report-of-DoT-2025-26",
                "text": "VIEW ALL",
                "title": "",
                "aria": "View 12 Annual Report of DoT 2025 26",
                "parent_text": "Annual Report of DoT 2025-26 12 04.06.2026 VIEW ALL",
            },
        ],
        "spa_clickables": [],
        "headings": [],
        "pagination_links": [],
        "has_challenge": False,
        "has_pdf_viewer": False,
    }
    mgr._workers[sess.session_id] = fake_worker

    insp = mgr.inspect_current_page(sess.session_id, auto_acquire=False)
    assert insp["candidates_found"] == 1
    assert insp["selected_candidate"]["format"] == "DETAIL_PAGE"
    assert "annual-report-of-dot-2025-26" in insp["selected_candidate"]["document_url"]


def test_dot_failure_preserves_existing_baseline():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(
        source_name="DoT",
        source_url="https://www.dot.gov.in/documents?page=1",
        organization="Ministry of Communications",
        publication_name="DoT Reports",
        frequency=UpdateFrequency.DAILY,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="149",
        table_name="State-wise Telephones per 100 Population",
        organization="Ministry of Communications",
        website_url="https://www.dot.gov.in/documents?page=1",
        monitoring_endpoint_url="https://www.dot.gov.in/static/uploads/2025/old_ar.pdf",
        publication_target="Annual Report of DoT",
        current_hash=VALID_PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="149", current_sha256=VALID_PDF_SHA))
    db.commit()

    ok, _, _ = OnboardingService.save_onboarded_table(
        session=db,
        config={
            "table_id": tbl.id,
            "is_reconfiguration": True,
            "table_number": "149",
            "table_name": tbl.table_name,
            "organization": tbl.organization,
            "source_url": tbl.website_url,
            "publication_target": "Annual Report of DoT",
        },
        initial_snapshot={
            "title": "Annual Report of DoT 2025-26",
            "document_url": "https://www.dot.gov.in/documents/reports/annual-report-of-dot-2025-26",
            "format": "HTML",
            "validation_status": "INVALID",
            "sha256": None,
        },
    )
    assert ok is False

    db_fresh = Session()
    ms_fresh = db_fresh.query(MonitoringState).filter(MonitoringState.table_number == "149").first()
    assert ms_fresh is not None
    assert ms_fresh.current_sha256 == VALID_PDF_SHA
    db.close()
    db_fresh.close()
