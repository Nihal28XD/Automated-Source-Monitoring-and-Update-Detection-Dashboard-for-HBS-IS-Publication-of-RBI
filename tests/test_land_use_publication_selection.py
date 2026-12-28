"""Acceptance tests for dynamic latest-edition publication selection (Land Use Statistics at a Glance & general)."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

import fitz  # PyMuPDF
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import (
    PublicationFamilyMatcher,
    filter_and_validate_candidates,
    parse_period_and_years,
    rank_and_select_latest_candidate,
)
from scrapers.html_scraper import HTMLScraper
from services.monitor_service import MonitorService


def _make_pdf_bytes(lines: list[str], meta_title: str = "") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    y = 72
    for ln in lines:
        page.insert_text((72, y), ln)
        y += 18
    if meta_title:
        doc.set_metadata({"title": meta_title})
    data = doc.tobytes()
    doc.close()
    return data


def _make_desagri_html(rows_html: str) -> bytes:
    return (
        f"""<!DOCTYPE html>
<html>
<head><title>Land Use Statistics – At a Glance</title></head>
<body>
  <main>
    <table>
      <thead><tr><th>Details</th><th>Document</th></tr></thead>
      <tbody>
        {rows_html}
      </tbody>
    </table>
  </main>
</body>
</html>"""
    ).encode("utf-8")


def _make_source_and_table() -> tuple[Source, HBSTable]:
    src = Source(
        source_name="DESAGRI Land Use Statistics",
        organization="Directorate of Economics and Statistics",
        publication_name="Land Use Statistics at a Glance",
        source_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl = HBSTable(
        table_number="053",
        table_name="State-wise Pattern of Land Use - Gross Sown Area",
        source=src,
        organization="Directorate of Economics and Statistics",
        website_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        publication_target="Land Use Statistics at a Glance",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.HTML,
        active=True,
    )
    return src, tbl


def _mock_response(url: str, content: bytes, content_type: str = "application/pdf") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.url = url
    resp.content = content
    resp.headers = {"Content-Type": content_type}
    resp.elapsed = None
    return resp


def test_1_calendar_before_report_selects_actual_report_and_computes_exact_sha256():
    src, tbl = _make_source_and_table()
    html_bytes = _make_desagri_html(
        """
        <tr>
          <td>Annual Release Calendar of the Dataset: Land Use Statistics at a Glance</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/03/Annual-Release-Calendar-ARC-of-LUS-.pdf">Download File (English)</a> 140 KB</td>
        </tr>
        <tr>
          <td>National Metadata Structure (NMDS) of Land Use Statistics at a Glance</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/03/Metadata-for-LUS.pdf">Download File (English)</a> 759 KB</td>
        </tr>
        <tr>
          <td>LAND USE STATISTICS AT A GLANCE 2024-2025</td>
          <td>
            <a href="https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf">Download File (English)</a> 22 MB
            <a href="https://desagri.gov.in/wp-content/uploads/2026/06/Forwarding-letter.pdf">Download File (Hindi)</a> 2 MB
          </td>
        </tr>
        """
    )
    report_pdf = _make_pdf_bytes(
        [
            "Land Use Statistics at a Glance 2024-25",
            "State/UT-wise Land Use Classification, Irrigated Area and Area Under Crops",
        ],
        meta_title="Land Use Statistics at a Glance 2024-25",
    )
    expected_sha = hashlib.sha256(report_pdf).hexdigest()

    scraper = HTMLScraper(src, hbs_table=tbl)
    scraper._response = _mock_response(tbl.website_url, html_bytes, "text/html; charset=utf-8")
    scraper.safe_request = lambda url, headers=None: _mock_response(url, report_pdf, "application/pdf")

    meta = scraper.extract_metadata(html_bytes)
    assert scraper.validate(meta) is True
    assert meta.document_url == "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf"
    assert meta.publication_year == 2025
    assert meta.publication_period == "2024-2025"
    assert meta.file_hash == expected_sha
    assert meta.diagnostics["detected_edition"] == "2024-2025"
    assert meta.diagnostics["acquired_file_type"] == "PDF"
    assert len(meta.diagnostics["rejected_alternatives"]) >= 3


def test_2_and_3_and_7_newer_edition_wins_dynamically_without_hardcoded_years():
    # Arbitrary future editions 2027-28 vs 2026-27 (proving no year is hardcoded)
    cands = [
        {
            "title": "Land Use Statistics at a Glance 2026-27",
            "url": "https://desagri.gov.in/wp-content/uploads/2027/06/LUS-2026-27.pdf",
            "order_index": 0,
        },
        {
            "title": "Land Use Statistics at a Glance 2027-28",
            "url": "https://desagri.gov.in/wp-content/uploads/2028/06/LUS-2027-28.pdf",
            "order_index": 1,
        },
    ]
    accepted, _ = filter_and_validate_candidates(
        cands,
        publication_target="Land Use Statistics at a Glance",
        organization="Directorate of Economics and Statistics",
        endpoint_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
    )
    assert len(accepted) == 2
    selected = rank_and_select_latest_candidate(
        accepted,
        publication_target="Land Use Statistics at a Glance",
    )
    assert selected is not None
    assert selected["url"].endswith("LUS-2027-28.pdf")
    assert selected["end_year"] == 2028


def test_4_calendar_with_newer_year_is_rejected():
    cands = [
        {
            "title": "Annual Release Calendar of the Dataset: Land Use Statistics at a Glance 2027-28",
            "url": "https://desagri.gov.in/wp-content/uploads/2027/03/Annual-Release-Calendar-ARC-of-LUS-2027-28.pdf",
            "order_index": 0,
        },
        {
            "title": "LAND USE STATISTICS AT A GLANCE 2024-2025",
            "url": "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf",
            "order_index": 1,
        },
    ]
    accepted, rejected = filter_and_validate_candidates(
        cands,
        publication_target="Land Use Statistics at a Glance",
        endpoint_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
    )
    assert len(accepted) == 1
    assert accepted[0]["url"].endswith("LUS-2024-25.pdf")
    assert len(rejected) == 1
    assert "calendar" in rejected[0]["reason"].lower()


def test_bare_annual_publication_is_not_rejected():
    res = PublicationFamilyMatcher.match_candidate(
        "Land Use Statistics at a Glance",
        "Annual Statistical Publication: Land Use Statistics at a Glance 2024-25",
        "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf",
    )
    assert res.is_match is True
    # Also verify upload path /2026/06/ does not override 2024-25
    period, sy, ey = parse_period_and_years(
        "Land Use Statistics at a Glance",
        "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf",
    )
    assert period == "2024-2025"
    assert sy == 2024 and ey == 2025


def test_5_only_unrelated_attachments_reports_candidate_not_found():
    src, tbl = _make_source_and_table()
    html_bytes = _make_desagri_html(
        """
        <tr>
          <td>Annual Release Calendar of the Dataset: Land Use Statistics at a Glance</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/03/Annual-Release-Calendar-ARC-of-LUS-.pdf">Download File (English)</a></td>
        </tr>
        <tr>
          <td>National Metadata Structure (NMDS) of Land Use Statistics at a Glance</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/03/Metadata-for-LUS.pdf">Download File (English)</a></td>
        </tr>
        <tr>
          <td>Forwarding Letter</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/06/Forwarding-letter.pdf">Download File (Hindi)</a></td>
        </tr>
        """
    )
    scraper = HTMLScraper(src, hbs_table=tbl)
    scraper._response = _mock_response(tbl.website_url, html_bytes, "text/html; charset=utf-8")

    meta = scraper.extract_metadata(html_bytes)
    assert scraper.validate(meta) is False
    assert meta.file_hash is None


def test_6_pdf_internal_inspection_extracts_missing_edition_and_rejects_disguised_calendar():
    src, tbl = _make_source_and_table()
    # Link text omits year; PDF internal page supplies 2024-25
    html_bytes = _make_desagri_html(
        """
        <tr>
          <td>Land Use Statistics at a Glance</td>
          <td><a href="https://desagri.gov.in/wp-content/uploads/2026/06/lus-latest.pdf">Download File (English)</a></td>
        </tr>
        """
    )
    valid_pdf = _make_pdf_bytes(
        [
            "Land Use Statistics at a Glance: 2024-25",
            "Agricultural land utilisation, irrigated area and area under crops",
        ]
    )
    scraper = HTMLScraper(src, hbs_table=tbl)
    scraper._response = _mock_response(tbl.website_url, html_bytes, "text/html; charset=utf-8")
    scraper.safe_request = lambda url, headers=None: _mock_response(url, valid_pdf, "application/pdf")

    meta = scraper.extract_metadata(html_bytes)
    assert scraper.validate(meta) is True
    assert meta.publication_period == "2024-2025"
    assert meta.publication_year == 2025

    # Now disguise a Release Calendar under a clean link title -> must be rejected after PDF inspection
    disguised_calendar_pdf = _make_pdf_bytes(
        [
            "Annual Release Calendar of the Dataset: Land Use Statistics at a Glance",
            "Scheduled release dates for upcoming years",
        ]
    )
    scraper2 = HTMLScraper(src, hbs_table=tbl)
    scraper2._response = _mock_response(tbl.website_url, html_bytes, "text/html; charset=utf-8")
    scraper2.safe_request = lambda url, headers=None: _mock_response(url, disguised_calendar_pdf, "application/pdf")

    meta2 = scraper2.extract_metadata(html_bytes)
    assert scraper2.validate(meta2) is False
    assert meta2.file_hash is None
    assert meta2.status == "INVALID_ARTIFACT"


def test_9_existing_baseline_preserved_when_acquisition_or_validation_fails():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session: Session = TestingSession()
    try:
        src, tbl = _make_source_and_table()
        orig_hash = "f" * 64
        tbl.current_hash = orig_hash
        session.add(src)
        session.add(tbl)
        session.commit()

        # Simulate failed validation (only calendar present -> validate False)
        html_bytes = _make_desagri_html(
            """
            <tr>
              <td>Annual Release Calendar of the Dataset: Land Use Statistics at a Glance</td>
              <td><a href="https://desagri.gov.in/wp-content/uploads/2026/03/Annual-Release-Calendar-ARC-of-LUS-.pdf">Download File (English)</a></td>
            </tr>
            """
        )
        scraper = HTMLScraper(src, hbs_table=tbl)
        scraper._response = _mock_response(tbl.website_url, html_bytes, "text/html; charset=utf-8")
        meta = scraper.extract_metadata(html_bytes)
        assert scraper.validate(meta) is False

        session.refresh(tbl)
        assert tbl.current_hash == orig_hash
    finally:
        session.close()
        engine.dispose()
