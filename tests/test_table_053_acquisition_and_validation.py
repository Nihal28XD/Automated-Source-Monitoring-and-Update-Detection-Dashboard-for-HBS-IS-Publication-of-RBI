"""Acceptance tests for Table 053 acquisition, separate English/Hindi candidates, and PDF validation."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

import fitz

from services.artifact_validation_service import ArtifactValidationService
from services.interactive_browser_service import InteractiveBrowserManager, InteractiveBrowserSession


def _make_pdf_bytes(title_line: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), title_line)
    data = doc.tobytes()
    doc.close()
    return data


def test_1_separate_english_and_hindi_links_produce_distinct_candidates():
    mgr = InteractiveBrowserManager()
    session = InteractiveBrowserSession(
        session_id="sess-053",
        initial_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        target_publication="Land Use Statistics at a Glance",
        mode="discover_all",
        status="ACTIVE",
        current_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        table_name="State-wise Pattern of Land Use - Gross Sown Area",
    )
    mgr._sessions[session.session_id] = session

    fake_worker = MagicMock()
    # Simulate clean row-description extraction from JS DOM script
    fake_worker.submit.return_value = {
        "closed": False,
        "crashed": False,
        "elements": [
            {
                "href": "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf",
                "text": "Download File (English)",
                "title": "",
                "aria": "",
                "parent_text": "LAND USE STATISTICS AT A GLANCE 2024-2025",
            },
            {
                "href": "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25-Hindi.pdf",
                "text": "Download File (Hindi)",
                "title": "",
                "aria": "",
                "parent_text": "LAND USE STATISTICS AT A GLANCE 2024-2025",
            },
        ],
        "spa_clickables": [],
        "headings": [],
        "pagination_links": [],
        "has_challenge": False,
        "has_pdf_viewer": False,
    }
    mgr._workers[session.session_id] = fake_worker

    with patch("services.interactive_browser_service.validate_safe_url", return_value=(True, None)), \
         patch.object(mgr, "_is_worker_live", return_value=True):
        res = mgr.inspect_current_page(session.session_id)

    cands = res["candidates"]
    assert len(cands) == 2
    by_url = {c["document_url"]: c for c in cands}

    eng = by_url["https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf"]
    hin = by_url["https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25-Hindi.pdf"]

    assert eng["title"] == "LAND USE STATISTICS AT A GLANCE 2024-2025 (English)"
    assert hin["title"] == "LAND USE STATISTICS AT A GLANCE 2024-2025 (Hindi)"
    assert "Hindi" not in eng["title"]
    assert "English" not in hin["title"]
    assert eng["raw_metadata"]["language"] == "English"
    assert eng["raw_metadata"]["file_name"] == "LUS-2024-25.pdf"
    assert hin["raw_metadata"]["language"] == "Hindi"
    assert hin["raw_metadata"]["file_name"] == "LUS-2024-25-Hindi.pdf"


def test_2_and_3_and_4_validate_candidate_acquires_exact_selected_file_and_computes_sha256():
    mgr = InteractiveBrowserManager()
    session = InteractiveBrowserSession(
        session_id="sess-053-dl",
        initial_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        target_publication="Land Use Statistics at a Glance",
        mode="discover_all",
        status="ACTIVE",
        current_url="https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/",
        table_name="State-wise Pattern of Land Use - Gross Sown Area",
    )
    mgr._sessions[session.session_id] = session

    eng_pdf = _make_pdf_bytes("Land Use Statistics at a Glance 2024-25")
    hin_pdf = _make_pdf_bytes("Land Use Statistics at a Glance Hindi Edition 2024-25")

    def _fake_worker_submit(fn, timeout=95.0):
        # Return whichever URL validate_candidate is requesting via closure
        for var in fn.__closure__ or []:
            if isinstance(var.cell_contents, str) and "LUS-2024-25-Hindi" in var.cell_contents:
                return hin_pdf, "application/pdf", 200
            if isinstance(var.cell_contents, str) and "LUS-2024-25" in var.cell_contents:
                return eng_pdf, "application/pdf", 200
        return None, None, None

    fake_worker = MagicMock()
    fake_worker.submit.side_effect = _fake_worker_submit
    mgr._workers[session.session_id] = fake_worker

    with patch("services.interactive_browser_service.validate_safe_url", return_value=(True, None)), \
         patch.object(mgr, "_is_worker_live", return_value=True):
        res_eng = mgr.validate_candidate(
            session.session_id,
            "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf",
            "LAND USE STATISTICS AT A GLANCE 2024-2025 (English)",
        )
        res_hin = mgr.validate_candidate(
            session.session_id,
            "https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25-Hindi.pdf",
            "LAND USE STATISTICS AT A GLANCE 2024-2025 (Hindi)",
        )

    assert res_eng["valid"] is True
    assert res_eng["acquisition_state"] == "VALIDATED"
    assert res_eng["sha256"] == hashlib.sha256(eng_pdf).hexdigest()

    assert res_hin["valid"] is True
    assert res_hin["sha256"] == hashlib.sha256(hin_pdf).hexdigest()
    assert res_eng["sha256"] != res_hin["sha256"]


def test_5_and_6_html_error_and_incomplete_pdf_are_rejected_without_checksum():
    html_err = b"<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    res_html = ArtifactValidationService.verify_acquisition_integrity(
        html_err,
        mime_type="text/html",
        filename="LUS-2024-25.pdf",
        http_status=200,
        expected_title="Land Use Statistics at a Glance",
    )
    assert res_html.valid is False
    assert res_html.sha256 is None

    truncated_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\n"
    res_trunc = ArtifactValidationService.verify_acquisition_integrity(
        truncated_pdf,
        mime_type="application/pdf",
        filename="LUS-2024-25.pdf",
        http_status=200,
        expected_title="Land Use Statistics at a Glance",
    )
    assert res_trunc.valid is False
    assert res_trunc.sha256 is None
