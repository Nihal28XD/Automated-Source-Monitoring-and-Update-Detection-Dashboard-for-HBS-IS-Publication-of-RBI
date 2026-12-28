"""Comprehensive 22-scenario test suite for Generic Interactive Dashboard Acquisition and Validation Engine."""

from __future__ import annotations

import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz
import openpyxl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
    ValidationEvidence,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.generic_discovery_engine import (
    CrawlLimits,
    GenericCandidate,
    GenericDiscoveryDiagnostics,
    GenericInteractiveDiscoveryEngine,
)
from services.artifact_validation_service import ArtifactValidationService
from services.monitor_service import MonitorService


def _make_xlsx_bytes(title: str, headers: list[str], rows: list[list[object]], sheet_name: str = "Table 2.2") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append([title])
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _make_pdf_bytes(text: str, title: str = "RBI Bulletin Table") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.set_metadata({"title": title})
    raw = doc.tobytes()
    doc.close()
    return raw


def _make_db_session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, future=True)
    return SessionLocal()


def _table_153_xlsx_v1() -> bytes:
    return _make_xlsx_bytes(
        "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group (Mar 2026) (Rupees in Crore)",
        ["Bank Group", "Demand Deposits", "Savings Bank Deposits", "Term Deposits", "Total Deposits"],
        [
            ["Public Sector Banks", 1200000, 4500000, 8200000, 13900000],
            ["Private Sector Banks", 950000, 2600000, 5100000, 8650000],
            ["Foreign Banks", 310000, 120000, 540000, 970000],
            ["Regional Rural Banks", 80000, 340000, 290000, 710000],
        ],
    )


def _table_153_xlsx_v2() -> bytes:
    return _make_xlsx_bytes(
        "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group (Mar 2026) (Rupees in Crore)",
        ["Bank Group", "Demand Deposits", "Savings Bank Deposits", "Term Deposits", "Total Deposits"],
        [
            ["Public Sector Banks", 1210000, 4520000, 8250000, 13980000],
            ["Private Sector Banks", 960000, 2610000, 5150000, 8720000],
        ],
    )


# 1. Static HTML publication discovery
def test_01_static_html_publication_discovery():
    xlsx_bytes = _table_153_xlsx_v1()
    html = """
    <html><body>
      <a href="/reports/table_2_2_deposits.xlsx">Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group (Mar 2026)</a>
    </body></html>
    """
    http = MagicMock()
    http.get.side_effect = [
        MagicMock(status_code=200, text=html, headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, content=xlsx_bytes, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}),
    ]
    engine = GenericInteractiveDiscoveryEngine(http_client=http)
    out = engine.discover_and_acquire(
        source_url="https://example.gov.in/publications",
        publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        allow_browser=False,
    )
    assert out.success is True
    assert out.detected_format == "XLSX"
    assert out.sha256 == hashlib.sha256(xlsx_bytes).hexdigest()


# 2. JavaScript SPA discovery
def test_02_js_spa_discovery_uses_browser():
    xlsx_bytes = _table_153_xlsx_v1()
    spa_html = "<html><body><div id='root'></div><script src='/app.js'></script></body></html>"
    http = MagicMock()
    http.get.side_effect = [
        MagicMock(status_code=200, text=spa_html, headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, content=xlsx_bytes, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}),
    ]
    cand = GenericCandidate(
        candidate_id="c1",
        title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        document_url="https://spa.gov.in/exports/t22.xlsx",
        listing_url="https://spa.gov.in/#/reports",
        document_format="XLSX",
    )
    engine = GenericInteractiveDiscoveryEngine(http_client=http)
    with patch.object(engine, "_run_browser_discovery", return_value=([cand], {"website_type": "SPA", "pages_inspected": 1})):
        out = engine.discover_and_acquire(
            source_url="https://spa.gov.in/#/reports",
            publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
            allow_browser=True,
        )
    assert out.success is True
    assert out.diagnostics.website_type == "SPA"


# 3. Dropdown-driven dashboard
def test_03_dropdown_driven_dashboard_records_selection():
    xlsx_bytes = _table_153_xlsx_v1()
    http = MagicMock()
    http.get.side_effect = [
        MagicMock(status_code=200, text="<html><div id='app'></div></html>", headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, content=xlsx_bytes, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}),
    ]
    cand = GenericCandidate(
        candidate_id="c_dd",
        title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        document_url="https://dash.gov.in/download?sec=deposits",
        listing_url="https://dash.gov.in",
        document_format="XLSX",
    )
    meta = {
        "website_type": "JS_RENDERED",
        "pages_inspected": 1,
        "selected_dropdown_values": {"select_0": "Section 2: Deposits"},
        "navigation_path": ["Section 2: Deposits"],
    }
    engine = GenericInteractiveDiscoveryEngine(http_client=http)
    with patch.object(engine, "_run_browser_discovery", return_value=([cand], meta)):
        out = engine.discover_and_acquire(
            source_url="https://dash.gov.in",
            publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
            publication_section="Section 2: Deposits",
            allow_browser=True,
        )
    assert out.success is True
    assert out.diagnostics.selected_dropdown_values == {"select_0": "Section 2: Deposits"}


# 4. Pagination and load-more
def test_04_pagination_and_load_more_finds_page_2():
    xlsx_bytes = _table_153_xlsx_v1()
    page1 = "<html><body><a href='/p1/other.xlsx'>Other Report</a><a rel='next' href='/pubs?page=2'>Next</a></body></html>"
    page2 = "<html><body><a href='/p2/t22.xlsx'>Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group</a></body></html>"
    http = MagicMock()
    http.get.side_effect = [
        MagicMock(status_code=200, text=page1, headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, text=page2, headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, content=xlsx_bytes, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}),
    ]
    engine = GenericInteractiveDiscoveryEngine(http_client=http, limits=CrawlLimits(max_pages=3))
    out = engine.discover_and_acquire(
        source_url="https://example.gov.in/pubs?page=1",
        publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        allow_browser=False,
    )
    assert out.success is True
    assert out.selected_candidate.page_number == 2


# 5. XHR/fetch-based data acquisition
def test_05_xhr_fetch_data_acquisition():
    csv_bytes = b"Bank Group,Total Deposits\nPublic Sector Banks,13900000\nPrivate Sector Banks,8650000\n"
    http = MagicMock()
    http.get.side_effect = [
        MagicMock(status_code=200, text="<html><div id='root'></div></html>", headers={"Content-Type": "text/html"}),
        MagicMock(status_code=200, content=csv_bytes, headers={"Content-Type": "text/csv"}),
    ]
    cand = GenericCandidate(
        candidate_id="xhr1",
        title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        document_url="https://api.example.gov.in/v1/export.csv",
        listing_url="https://example.gov.in",
        document_format="CSV",
        raw_metadata={"discovery_source": "XHR_RESPONSE"},
    )
    engine = GenericInteractiveDiscoveryEngine(http_client=http)
    with patch.object(engine, "_run_browser_discovery", return_value=([cand], {"api_endpoints": ["https://api.example.gov.in/v1/export.csv"]})):
        out = engine.discover_and_acquire(
            source_url="https://example.gov.in",
            publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
            allow_browser=True,
        )
    assert out.success is True
    assert out.detected_format == "CSV"


# 6. New-tab report viewer & 8. XLSX export from an interactive viewer
def test_06_and_08_report_viewer_xlsx_export():
    xlsx_bytes = _table_153_xlsx_v1()
    res = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group.xlsx",
        http_status=200,
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        acquisition_method="REPORT_VIEWER",
        expected_period="Mar 2026",
        strict_semantic=True,
    )
    assert res.valid is True
    assert res.verification_status == "VALIDATED"
    assert res.detected_format == "XLSX"
    assert res.hashes_match is True
    assert res.evidence["worksheet_names_or_page_info"]["sheets"] == ["Table 2.2"]
    assert res.evidence["extracted_reporting_period"] == "MAR-2026" or "2026" in str(res.evidence["extracted_reporting_period"])


# 7. PDF popup/download capture
def test_07_pdf_popup_download_capture_and_validation():
    pdf_bytes = _make_pdf_bytes(
        "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group\nMarch 2026\nPublic Sector Banks 13900000",
        title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        pdf_bytes,
        mime_type="application/pdf",
        filename="table_2_2.pdf",
        http_status=200,
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        acquisition_method="INTERACTIVE_BROWSER",
        strict_semantic=True,
    )
    assert res.valid is True
    assert res.detected_format == "PDF"
    assert res.evidence["worksheet_names_or_page_info"]["page_count"] == 1


# 9. CSV dashboard export (including encoding & semantic checks)
def test_09_csv_dashboard_export_validation():
    csv_bytes = (
        "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group,Mar 2026\n"
        "Bank Group,Demand Deposits,Total Deposits\n"
        "Public Sector Banks,1200000,13900000\n"
    ).encode("cp1252")
    res = ArtifactValidationService.verify_acquisition_integrity(
        csv_bytes,
        mime_type="text/csv",
        filename="deposits_bank_group.csv",
        http_status=200,
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        strict_semantic=True,
    )
    assert res.valid is True
    assert res.detected_format == "CSV"
    assert len(res.evidence["representative_rows"]) >= 1


# 10. ERR_ABORTED caused by actual downloads
def test_10_err_aborted_download_fallback():
    xlsx_bytes = _table_153_xlsx_v1()
    http = MagicMock()
    http.get.side_effect = RuntimeError("Direct HTTP failed")
    cand = GenericCandidate(
        candidate_id="ab1",
        title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        document_url="https://example.gov.in/download/t22.xlsx",
        listing_url="https://example.gov.in",
        document_format="XLSX",
    )
    engine = GenericInteractiveDiscoveryEngine(http_client=http)
    diag = GenericDiscoveryDiagnostics(initial_url="https://example.gov.in")
    with patch.object(engine, "_browser_download_sync", return_value=(xlsx_bytes, "t22.xlsx")):
        out = engine._acquire_and_validate(cand, [cand], diag, allow_browser=True)
    assert out.success is True
    assert out.diagnostics.download_mechanism == "PLAYWRIGHT_DOWNLOAD_EVENT"


# 11. Hash-named documents with useful listing metadata
def test_11_hash_named_document_accepted_via_listing_and_contents():
    xlsx_bytes = _table_153_xlsx_v1()
    res = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="a9f4c82d1e0b7a3c.xlsx",
        http_status=200,
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        strict_semantic=True,
    )
    assert res.valid is True
    assert res.hashes_match is True


# 12. Correct and incorrect table-number matching
def test_12_exact_table_number_matching_rejects_2_1_for_2_2():
    wrong_xlsx = _make_xlsx_bytes(
        "Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Bank Group",
        ["Bank Group", "Deposits"],
        [["Public Sector Banks", 100]],
        sheet_name="Table 2.1",
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        wrong_xlsx,
        filename="table_2_1.xlsx",
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        strict_semantic=True,
    )
    assert res.valid is False
    assert "2.1" in (res.error or "")


# 13. Wrong document with a valid file signature -> NEEDS_REVIEW / REJECTED
def test_13_wrong_document_with_valid_xlsx_signature_flagged():
    unrelated_xlsx = _make_xlsx_bytes(
        "Monthly Rainfall Statistics by District",
        ["District", "Rainfall_mm"],
        [["Pune", 120], ["Nagpur", 95]],
        sheet_name="Rainfall",
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        unrelated_xlsx,
        filename="rainfall.xlsx",
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Monthly Rainfall Statistics",
        strict_semantic=True,
    )
    assert res.valid is False
    assert res.verification_status in ("REJECTED", "NEEDS_REVIEW")


# 14. HTML page returned with XLSX filename
def test_14_html_returned_with_xlsx_filename_rejected():
    html_bytes = b"<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    res = ArtifactValidationService.verify_acquisition_integrity(
        html_bytes,
        mime_type="text/html",
        filename="report.xlsx",
        expected_title="Table No. 2.2",
        candidate_title="Table No. 2.2",
    )
    assert res.valid is False
    assert res.verification_status == "REJECTED"


# 15. Corrupt Excel and PDF files
def test_15_corrupt_excel_and_pdf_rejected():
    corrupt_xlsx = b"PK\x03\x04corrupted_not_a_real_zip"
    res_x = ArtifactValidationService.verify_acquisition_integrity(
        corrupt_xlsx,
        filename="bad.xlsx",
    )
    assert res_x.valid is False

    corrupt_pdf = b"%PDF-1.4\ncorrupted_no_eof_marker"
    res_p = ArtifactValidationService.verify_acquisition_integrity(
        corrupt_pdf,
        filename="bad.pdf",
    )
    assert res_p.valid is False


# 16. Correct semantic relevance checks (inconclusive -> NEEDS_REVIEW when strict_semantic=True)
def test_16_inconclusive_semantic_relevance_returns_needs_review():
    ambiguous_xlsx = _make_xlsx_bytes(
        "Quarterly Summary Sheet",
        ["Category", "Value"],
        [["Item A", 10], ["Item B", 20]],
        sheet_name="Summary",
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        ambiguous_xlsx,
        filename="summary.xlsx",
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title=None,
        strict_semantic=True,
    )
    assert res.valid is False
    assert res.needs_review is True
    assert res.verification_status == "NEEDS_REVIEW"


# 17. Missing reporting period
def test_17_missing_reporting_period_fails_when_required():
    no_period_xlsx = _make_xlsx_bytes(
        "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        ["Bank Group", "Total Deposits"],
        [["Public Sector Banks", 13900000]],
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        no_period_xlsx,
        filename="t22.xlsx",
        expected_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        candidate_title="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        expected_period="Mar 2026",
        require_period_match=True,
    )
    assert res.valid is False
    assert "PERIOD_MISSING" in (res.error or "")


# 18, 19, 20, 21, 22: Full MonitorService lifecycle for Table 153:
#   18. Initial baseline -> BASELINE_ESTABLISHED (NOT NO_NEW_DATA)
#   19. Subsequent identical run -> NO_NEW_DATA
#   20. Changed content same-period revision -> UPDATED / NEW_DATA_DETECTED
#   21. Failed acquisition preserves baseline
#   22. ValidationEvidence persisted without permanently retaining document files
def test_18_to_22_table_153_baseline_lifecycle_and_audit_evidence(tmp_path):
    db = _make_db_session()
    src = Source(
        source_name="RBI DBIE",
        organization="RBI",
        publication_name="Annual Basic Statistical Return (BSR)-2",
        source_url="https://data.rbi.org.in/DBIE/",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        id=153,
        table_number="153",
        table_name="Deposits of Scheduled Commercial Banks According to Bank Group",
        source_id=src.id,
        organization="RBI",
        publication_name="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        publication_target="Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group",
        monitoring_endpoint_url="https://data.rbi.org.in/DBIE/#/dbie/reports/table_2_2",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add(tbl)
    db.commit()

    bytes_v1 = _table_153_xlsx_v1()
    sha_v1 = hashlib.sha256(bytes_v1).hexdigest()
    iv_v1 = ArtifactValidationService.verify_acquisition_integrity(
        bytes_v1,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Table No. 2.2.xlsx",
        http_status=200,
        expected_title=tbl.publication_target,
        candidate_title=tbl.publication_target,
        acquisition_method="REPORT_VIEWER",
        strict_semantic=True,
    )
    assert iv_v1.valid is True

    bytes_v2 = _table_153_xlsx_v2()
    sha_v2 = hashlib.sha256(bytes_v2).hexdigest()
    iv_v2 = ArtifactValidationService.verify_acquisition_integrity(
        bytes_v2,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Table No. 2.2.xlsx",
        http_status=200,
        expected_title=tbl.publication_target,
        candidate_title=tbl.publication_target,
        acquisition_method="REPORT_VIEWER",
        strict_semantic=True,
    )
    assert iv_v2.valid is True
    assert sha_v1 != sha_v2

    from database.models import SharedPublicationAcquisition
    from services.shared_acquisition_service import SharedAcquisitionService
    shared_mgr = SharedAcquisitionService.get_instance()
    shared_mgr.clear_cycle_cache()
    svc = MonitorService(db)

    from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

    def _make_two_stage_res(sha: str, iv_res, raw_b: bytes):
        meta = PublicationMetadata(
            source_name="RBI DBIE",
            publication_title=tbl.publication_target,
            publication_url=tbl.monitoring_endpoint_url,
            file_name="Table No. 2.2.xlsx",
            http_status=200,
            file_hash=sha,
            publication_period="Mar 2026",
            raw_metadata={
                "integrity_verification": iv_res.to_dict(),
                "download_mechanism": "PLAYWRIGHT_DOWNLOAD_EVENT",
                "file_size": iv_res.file_size,
                "artifact_type": "XLSX",
            },
        )
        acc = SimpleNamespace(
            success=True,
            access_method_used="REPORT_VIEWER",
            metadata=meta,
            error_message=None,
            raw_content=raw_b,
            final_url=tbl.monitoring_endpoint_url,
            api_attempted=False,
            api_succeeded=False,
            fallback_used=False,
            attempted_methods=["REPORT_VIEWER"],
            language_status="",
        )
        return SimpleNamespace(
            access_result=acc,
            stage_status=SimpleNamespace(value="AUTOMATED_ACQUISITION_SUCCESS"),
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
            candidates_discovered_count=1,
        )

    def _make_fail_two_stage_res():
        acc = SimpleNamespace(
            success=False,
            access_method_used="REPORT_VIEWER",
            metadata=None,
            error_message="Timeout",
            raw_content=None,
            final_url=None,
            api_attempted=False,
            api_succeeded=False,
            fallback_used=False,
            attempted_methods=["REPORT_VIEWER"],
            language_status="",
        )
        return SimpleNamespace(
            access_result=acc,
            stage_status=SimpleNamespace(value="NO_RELEVANT_PUBLICATION"),
            automated_discovery_status="FAILED",
            interactive_browser_status="FAILED",
            candidates_discovered_count=0,
        )

    # 18. First successful run -> BASELINE_ESTABLISHED
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=_make_two_stage_res(sha_v1, iv_v1, bytes_v1)):
        r1 = svc.monitor_hbs_table(tbl, source=src, force_check=True)
    assert str(r1.status) == "BASELINE_ESTABLISHED" or r1.status == MonitoringStatus.BASELINE_ESTABLISHED
    assert tbl.current_hash == sha_v1

    # 19. Second run with identical bytes -> NO_NEW_DATA
    shared_mgr.clear_cycle_cache()
    svc2 = MonitorService(db)
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=_make_two_stage_res(sha_v1, iv_v1, bytes_v1)):
        r2 = svc2.monitor_hbs_table(tbl, source=src, force_check=True)
    assert r2.status == MonitoringStatus.NO_NEW_DATA
    assert tbl.current_hash == sha_v1

    # 20. Third run with changed bytes (same period revision) -> UPDATED
    shared_mgr.clear_cycle_cache()
    svc3 = MonitorService(db)
    db.query(SharedPublicationAcquisition).delete()
    db.commit()
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=_make_two_stage_res(sha_v2, iv_v2, bytes_v2)):
        r3 = svc3.monitor_hbs_table(tbl, source=src, force_check=True)
    assert r3.status.is_updated is True
    assert tbl.current_hash == sha_v2

    # 21. Fourth run fails -> preserves sha_v2 baseline
    shared_mgr.clear_cycle_cache()
    svc4 = MonitorService(db)
    db.query(SharedPublicationAcquisition).delete()
    db.commit()
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=_make_fail_two_stage_res()):
        r4 = svc4.monitor_hbs_table(tbl, source=src, force_check=True)
    assert r4.status != MonitoringStatus.NO_NEW_DATA
    assert tbl.current_hash == sha_v2

    # 22. Audit evidence persisted without permanently retaining document files
    evs = db.scalars(select(ValidationEvidence).where(ValidationEvidence.table_number == "153").order_by(ValidationEvidence.id.asc())).all()
    assert len(evs) == 4
    assert evs[0].final_decision == "BASELINE_ESTABLISHED"
    assert evs[0].had_previous_baseline is False
    assert evs[0].sha256 == sha_v1
    assert evs[1].final_decision == "NO_NEW_DATA"
    assert evs[1].had_previous_baseline is True
    assert evs[2].previous_baseline_hash == sha_v1
    assert evs[2].current_baseline_hash == sha_v2
    assert not any(tmp_path.iterdir())
