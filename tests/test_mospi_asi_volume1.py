"""Deterministic regression tests for MoSPI ASI Volume I discovery, matching, detail-page traversal, and baseline safety."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringState, Source, UpdateFrequency
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from services.onboarding_service import OnboardingService


VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_PDF_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _make_mospi_adapter(target_title: str, section: str = "Annual Survey of Industries (ASI)") -> MOSPIDiscoveryAdapter:
    src = Source(
        source_name="MoSPI",
        source_url="https://mospi.gov.in/publications-reports",
        organization="Ministry of Statistics and Programme Implementation",
        publication_name="MoSPI Publications",
        frequency=UpdateFrequency.MONTHLY,
    )
    tbl = HBSTable(
        table_number="119",
        table_name="State-wise Physical Working Capital",
        organization="Ministry of Statistics and Programme Implementation",
        website_url="https://mospi.gov.in/publications-reports",
        monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
        publication_target=target_title,
        publication_section=section,
    )
    return MOSPIDiscoveryAdapter(src, tbl, target_url="https://mospi.gov.in/publications-reports")


def test_asi_volume1_title_variations_and_rejections():
    ad = _make_mospi_adapter("ASI Volume 1")

    # 1, 2, 3: Exact, Roman numeral, and full title with year
    assert ad.is_strict_target_match("ASI Volume 1", "ASI Volume 1") is True
    assert ad.is_strict_target_match("ASI 2024-2025 Volume I", "ASI Volume 1") is True
    assert ad.is_strict_target_match("Annual Survey of Industries: 2024-2025 — Volume I", "ASI Volume 1") is True
    assert ad.is_strict_target_match("ASI 2024-2025 Volume I", "Annual Survey of Industries: 2024-2025 — Volume I") is True

    # 7, 8: Reject Summary Results, Factsheet, Press Note, Manual, Schedule, Volume II
    assert ad.is_strict_target_match("ASI Summary Results 2024-2025", "ASI Volume 1") is False
    assert ad.is_strict_target_match("Factsheet ASI 2024-25", "ASI Volume 1") is False
    assert ad.is_strict_target_match("ASI 2023-24 Press Release and Website Tables", "ASI Volume 1") is False
    assert ad.is_strict_target_match("ASI 2024-25 Press Note", "ASI Volume 1") is False
    assert ad.is_strict_target_match("ASI Instruction Manual 2024-25", "ASI Volume 1") is False
    assert ad.is_strict_target_match("ASI schedule 2024-25", "ASI Volume 1") is False
    assert ad.is_strict_target_match("ASI 2024-2025 Volume II", "ASI Volume 1") is False

    # 12: ASI Summary Results and EnviStats still match their own targets
    assert ad.is_strict_target_match("ASI Summary Results 2024-2025", "ASI Summary Results") is True
    assert ad.is_strict_target_match("ASI 2024-2025 Volume I", "ASI Summary Results") is False
    assert ad.is_strict_target_match("EnviStats India 2025: Environment Statistics", "EnviStats India") is True


def test_mospi_multiple_editions_latest_and_future_year_selection():
    ad = _make_mospi_adapter("ASI Volume 1")

    mock_categories = [
        {"id": 5, "category_name": "Annual Survey of Industries (ASI)", "sub_categories": []}
    ]
    mock_listings = {
        "data": [
            {
                "id": 101,
                "title": "ASI 2023-24 Volume I",
                "published_year": "2025-09-01",
                "file_one": {"path": "/uploads/ASI_Vol_I_2023-24.pdf"},
            },
            {
                "id": 102,
                "title": "ASI Summary Results 2025-2026",
                "published_year": "2026-11-01",
                "file_one": {"path": "/uploads/Summary_Results_2025-26.pdf"},
            },
            {
                "id": 103,
                "title": "ASI 2024-2025 Volume I",
                "published_year": "2026-10-15",
                "file_one": {"path": "/uploads/Volume-I_ASI_2024-25.pdf"},
            },
            {
                "id": 104,
                "title": "Annual Survey of Industries: 2025-2026 — Volume I",
                "published_year": "2027-01-10",
                "file_one": {"path": "/uploads/Volume-I_ASI_2025-26.pdf"},
            },
        ]
    }

    with patch.object(ad, "_fetch_categories", return_value=mock_categories), patch.object(
        ad, "_post_json", return_value=mock_listings
    ):
        res = ad.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    # Future-year edition 2025-2026 selected over 2024-2025 and 2023-24, ignoring Summary Results
    assert "2025-2026" in res.selected_candidate["title"]
    assert res.selected_candidate["end_year"] == 2026


def test_mospi_detail_page_traversal_when_listing_has_no_direct_pdf():
    ad = _make_mospi_adapter("ASI Volume 1")
    mock_categories = [
        {"id": 5, "category_name": "Annual Survey of Industries (ASI)", "sub_categories": []}
    ]
    # Listing entry has no direct PDF, only internal_page / item id
    mock_listings = {
        "data": [
            {
                "id": 205,
                "title": "Annual Survey of Industries 2024-2025",
                "published_year": "2026-11-20",
                "internal_page": "https://mospi.gov.in/publications-reports/innerpage/205",
            }
        ]
    }
    mock_chapters = {
        "data": [
            {
                "chapter_title": "ASI Volume I Complete Report",
                "file_one": {"path": "/uploads/Volume-I_ASI_2024-25.pdf"},
            },
            {
                "chapter_title": "ASI Summary Results",
                "file_one": {"path": "/uploads/Summary_Results_2024-25.pdf"},
            },
        ]
    }

    def fake_post(url, payload):
        if "get-web-chapter-data" in url:
            return mock_chapters
        return mock_listings

    with patch.object(ad, "_fetch_categories", return_value=mock_categories), patch.object(
        ad, "_post_json", side_effect=fake_post
    ):
        res = ad.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["document_url"].endswith("Volume-I_ASI_2024-25.pdf")
    assert res.selected_candidate["acquisition_state"] == "DOCUMENT_URL_RESOLVED"


def test_mospi_failure_preserves_existing_baseline():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(
        source_name="MoSPI",
        source_url="https://mospi.gov.in/publications-reports",
        organization="Ministry of Statistics and Programme Implementation",
        publication_name="MoSPI",
        frequency=UpdateFrequency.MONTHLY,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="119",
        table_name="State-wise Physical Working Capital",
        organization="Ministry of Statistics and Programme Implementation",
        website_url="https://mospi.gov.in/publications-reports",
        monitoring_endpoint_url="https://mospi.gov.in/uploads/old_asi_vol1.pdf",
        publication_target="ASI Volume 1",
        current_hash=VALID_PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="119", current_sha256=VALID_PDF_SHA))
    db.commit()

    ok, _, _ = OnboardingService.save_onboarded_table(
        session=db,
        config={
            "table_id": tbl.id,
            "is_reconfiguration": True,
            "table_number": "119",
            "table_name": tbl.table_name,
            "organization": tbl.organization,
            "source_url": tbl.website_url,
            "publication_target": "ASI Volume 1",
        },
        initial_snapshot={
            "title": "ASI Summary Results 2024-2025",
            "document_url": "https://mospi.gov.in/uploads/summary.pdf",
            "format": "PDF",
            "validation_status": "VALID",
            "sha256": VALID_PDF_SHA,
        },
    )
    assert ok is False

    db_fresh = Session()
    ms_fresh = db_fresh.query(MonitoringState).filter(MonitoringState.table_number == "119").first()
    assert ms_fresh is not None
    assert ms_fresh.current_sha256 == VALID_PDF_SHA
    db.close()
    db_fresh.close()


def test_sort_and_select_editions_prefers_2024_25_over_2021_22_final():
    from scrapers.discovery import PublicationFamilyMatcher

    cands = [
        {
            "title": "ASI Volume I 2021-22 Final.",
            "url": "https://www.mospi.gov.in/sites/default/files/asi_results/ASI%20Volume%20I%202021-22%20Final_compressed.pdf",
            "confidence_score": 0.95,
        },
        {
            "title": "ASI 2023-24 Volume I",
            "url": "https://www.mospi.gov.in/uploads/ASI_Vol_I_2023-24C-2.pdf",
            "confidence_score": 0.90,
        },
        {
            "title": "ASI 2024-2025 Volume I",
            "url": "https://www.mospi.gov.in/uploads/Volume-I_ASI_2024-25.pdf",
            "confidence_score": 0.88,
        },
        {
            "title": "ASI Volume I (No Year)",
            "url": "https://www.mospi.gov.in/uploads/asi_vol1.pdf",
            "confidence_score": 0.85,
        },
    ]
    sel, ranked = PublicationFamilyMatcher.sort_and_select_editions(cands)
    assert sel is not None
    assert "2024-2025" in sel["title"]
    assert sel["extracted_year"] == 2025
    assert [r["title"] for r in ranked] == [
        "ASI 2024-2025 Volume I",
        "ASI 2023-24 Volume I",
        "ASI Volume I 2021-22 Final.",
        "ASI Volume I (No Year)",
    ]
