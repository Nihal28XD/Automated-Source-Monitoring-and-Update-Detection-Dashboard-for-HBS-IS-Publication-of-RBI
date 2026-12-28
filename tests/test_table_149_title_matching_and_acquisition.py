"""Acceptance tests for Table 149 (DoT Annual Report) contextual matching & hash-filename acquisition."""

from __future__ import annotations

import hashlib
from typing import Any, Dict
from unittest.mock import MagicMock

import fitz

from scrapers.discovery import PublicationFamilyMatcher
from scrapers.generic_discovery_engine import (
    GenericInteractiveDiscoveryEngine,
    make_stable_candidate_id,
)
from services.artifact_validation_service import ArtifactValidationService


def _make_pdf(text: str, title_meta: str = "") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    if title_meta:
        doc.set_metadata({"title": title_meta})
    raw = doc.tobytes()
    doc.close()
    return raw


DOT_PDF_NO_META = _make_pdf(
    "Government of India\nMinistry of Communications\nDepartment of Telecommunications\nAnnual Report 2025-26",
    title_meta="",
)
DOT_PDF_2023 = _make_pdf(
    "Department of Telecommunications Annual Report 2023-24",
    title_meta="DoT Annual Report 2023-24",
)


class _FakeResp:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        content: bytes = b"",
        headers: Dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.content = content if content else text.encode("utf-8")
        self.headers = headers or {}


def test_1_hash_like_filename_matched_via_listing_metadata() -> None:
    res = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
        "https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
        organization="Department of Telecommunications",
        listing_title="Annual Report of DoT 2025-26",
        link_text="VIEW",
        parent_page="https://www.dot.gov.in/documents?page=2",
    )
    assert res.is_match is True


def test_2_meaningful_listing_text_without_pdf_metadata_title_passes_validation() -> None:
    integrity = ArtifactValidationService.verify_acquisition_integrity(
        DOT_PDF_NO_META,
        expected_title="Annual Report of DoT",
        candidate_title="Annual Report of Department of Telecommunications 2025-26",
        mime_type="application/pdf",
        source_url="https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
    )
    assert integrity.valid is True
    assert integrity.verification_status == "VALIDATED"
    assert integrity.sha256 == hashlib.sha256(DOT_PDF_NO_META).hexdigest()


def test_3_different_official_organization_naming_convention() -> None:
    res = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "Annual Report of Ministry of Communications 2025-26",
        "https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
        organization="Ministry of Communications",
        extracted_text="Department of Telecommunications Annual Report 2025-26",
    )
    assert res.is_match is True


def test_4_unrelated_annual_report_on_same_website_rejected() -> None:
    res = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "Annual Report of BSNL 2025-26",
        "https://www.dot.gov.in/static/uploads/2026/06/bsnl_ar.pdf",
        organization="Ministry of Communications",
    )
    assert res.is_match is False


def test_5_relevant_listing_title_pointing_to_invalid_pdf_rejected() -> None:
    html_fake_pdf = b"<!DOCTYPE html><html><body>Access Denied</body></html>"
    integrity = ArtifactValidationService.verify_acquisition_integrity(
        html_fake_pdf,
        expected_title="Annual Report of DoT",
        candidate_title="Annual Report of DoT 2025-26",
        mime_type="text/html",
        source_url="https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
    )
    assert integrity.valid is False
    assert integrity.verification_status == "REJECTED"


def test_6_exact_table_number_mismatch_preserved() -> None:
    res = PublicationFamilyMatcher.match_candidate(
        "Table 2.1 State-wise Telephones",
        "Table 2.10 State-wise Telephones",
        "https://www.dot.gov.in/files/table_2_10.pdf",
    )
    assert res.is_match is False
    assert res.match_type == "CONFLICT"


def test_7_hash_filename_candidate_discovered_on_page_2() -> None:
    p1 = """<html><body>
      <div class="row">Telecom Tariff Order <a href="/static/uploads/2026/01/aaaa.pdf">VIEW</a></div>
      <ul class="pagination"><a href="/documents?page=1">1</a><a href="/documents?page=2" rel="next">2</a></ul>
    </body></html>"""
    p2 = """<html><body>
      <div class="row">Annual Report of Department of Telecommunications 2025-26
        <a href="/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf">VIEW</a>
      </div>
      <ul class="pagination"><a href="/documents?page=1">1</a><a href="/documents?page=2">2</a></ul>
    </body></html>"""

    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text=p1, headers={"Content-Type": "text/html"})
        if "page=1" in url
        else _FakeResp(text=p2, headers={"Content-Type": "text/html"})
        if "page=2" in url
        else _FakeResp(content=DOT_PDF_NO_META, headers={"Content-Type": "application/pdf"})
    )

    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    out = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/documents?page=1",
        publication_target="Annual Report of DoT",
        organization="Ministry of Communications",
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate is not None
    assert out.selected_candidate.page_number == 2
    assert "1b7f9cd8891fa5bce85d9495cfb2836a.pdf" in out.selected_candidate.document_url
    assert out.sha256 == hashlib.sha256(DOT_PDF_NO_META).hexdigest()


def test_8_manually_selected_candidate_remains_selected_through_acquisition() -> None:
    p1 = """<html><body>
      <div class="row">Annual Report of Department of Telecommunications 2023-24
        <a href="/static/uploads/2024/06/old_hash.pdf">VIEW</a>
      </div>
      <div class="row">Annual Report of Department of Telecommunications 2025-26
        <a href="/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf">VIEW</a>
      </div>
    </body></html>"""

    mock_http = MagicMock()
    mock_http.get.side_effect = lambda url, **kw: (
        _FakeResp(text=p1, headers={"Content-Type": "text/html"})
        if "documents" in url
        else _FakeResp(content=DOT_PDF_2023, headers={"Content-Type": "application/pdf"})
    )

    eng = GenericInteractiveDiscoveryEngine(http_client=mock_http)
    # First discover without acquiring to get stable candidate_id
    disc = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/documents?page=1",
        publication_target="Annual Report of DoT",
        organization="Ministry of Communications",
        acquire_document=False,
        allow_browser=False,
    )
    older = next(c for c in disc.candidates if "old_hash.pdf" in c.document_url)
    expected_id = make_stable_candidate_id(older.document_url, older.title)
    assert older.candidate_id == expected_id

    acq = eng.discover_and_acquire(
        source_url="https://www.dot.gov.in/documents?page=1",
        publication_target="Annual Report of DoT",
        organization="Ministry of Communications",
        selected_candidate_id=older.candidate_id,
        acquire_document=True,
        allow_browser=False,
    )
    assert acq.success is True
    assert acq.selected_candidate is not None
    assert acq.selected_candidate.candidate_id == older.candidate_id
    assert "old_hash.pdf" in acq.selected_candidate.document_url
