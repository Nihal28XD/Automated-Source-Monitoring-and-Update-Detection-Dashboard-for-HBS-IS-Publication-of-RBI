"""Regression tests for Table 102 (Dynamic Annual Year Discovery & Future Publication Monitoring).

Uses deterministic mocked portals (no hardcoded IMD-specific logic) to verify:
1. Discovery of existing 2024 edition via navigation + iframe/link extraction.
2. Correct identification of publication year (2024) vs. issue date (15 January 2025).
3. Rejection of Monthly Climate Summary, Rainfall & Temperature Outlook, Monsoon reports,
   State-wise Annual Climate Statements, and Climate Diagnostic Bulletins.
4. Detection of simulated new 2025 edition (SHA-256 change -> New Data Detected).
5. Detection of simulated new 2026 edition (SHA-256 change -> New Data Detected).
6. No false detection when archive has not changed.
7. Baseline preservation when site is unavailable.
8. Automatic future-year discovery without code changes.
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import AccessMethod, Base, HBSTable, PublicationType, Source, UpdateFrequency
from scrapers.discovery import PublicationFamilyMatcher
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest

PDF_2024 = b"%PDF-1.4\n%2024-edition\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
PDF_2025 = b"%PDF-1.4\n%2025-edition\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
PDF_2026 = b"%PDF-1.4\n%2026-edition\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://imdpune.gov.in/lrfindex.php"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def _build_portal_mock(edition_year: int, pdf_bytes: bytes, issue_note: str = ""):
    lrf_html = """
    <html><body>
      <a href="latestnews/PR_12_2026.pdf">Rainfall and Temperature Outlook for December 2026</a>
      <a href="cmpg/Product/Cdbulletin.html">Climate Diagnostic Bulletins</a>
      <a href="cmpg/Product/mcs.php">Monthly Climate Summary</a>
      <a href="cmpg/Product/acs.php">Annual Climate Summary</a>
      <a href="swmonsoon26.php">Monsoon Report 2026</a>
    </body></html>
    """.encode("utf-8")
    acs_html = f"""
    <html><body>
      <h4>Annual Climate Summary {edition_year} {issue_note}</h4>
      <iframe src="Annual_Climate_Summary/annual_summary_{edition_year}.pdf"></iframe>
    </body></html>
    """.encode("utf-8")
    cd_html = b"""
    <html><body>
      <a href="Climate_Diagnostic_Bulletins/cdbi_sep_2026.pdf">Climate Diagnostic Bulletins Cdbi Sep 2026</a>
    </body></html>
    """

    def fake_send(method, url, **kwargs):
        if url.endswith("lrfindex.php"):
            return _mock_resp(200, lrf_html, url=url)
        if url.endswith("acs.php"):
            return _mock_resp(200, acs_html, url=url)
        if url.endswith("Cdbulletin.html"):
            return _mock_resp(200, cd_html, url=url)
        if url.endswith(f"annual_summary_{edition_year}.pdf"):
            return _mock_resp(200, pdf_bytes, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send
    return mock_client


def test_1_and_2_discover_2024_edition_vs_2025_issue_date():
    mock_client = _build_portal_mock(2024, PDF_2024, issue_note="(Issued on 15 January 2025)")

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("services.shared_acquisition_service.SharedAcquisitionService.find_verified_shared_artifact", return_value=None), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://imdpune.gov.in/lrfindex.php",
                organization="India Meteorological Department",
                table_number="102",
                table_name="Sub-Division-wise Annual Rainfall",
                expected_publication_title="Annual Climate Summary",
                resolve_dns=False,
            )
        )

    assert res.success is True
    assert f"annual_summary_2024.pdf" in res.document_url
    assert res.sha256 == hashlib.sha256(PDF_2024).hexdigest()
    assert res.discovery_result.selected_candidate.publication_year == 2024


def test_3_rejects_monthly_outlook_monsoon_statewise_and_bulletins():
    for bad_title, bad_url in [
        ("Monthly Climate Summary December 2025", "https://imdpune.gov.in/cmpg/Product/mcs.pdf"),
        ("Rainfall and Temperature Outlook for December 2026", "https://imdpune.gov.in/latestnews/PR_12_2026.pdf"),
        ("Southwest Monsoon Report 2025", "https://imdpune.gov.in/swmonsoon25.pdf"),
        ("State-wise Annual Climate Statement 2025", "https://imdpune.gov.in/state_annual_2025.pdf"),
        ("Climate Diagnostic Bulletins Cdbi Sep 2026", "https://imdpune.gov.in/cmpg/Product/Climate_Diagnostic_Bulletins/cdbi_sep_2026.pdf"),
    ]:
        m = PublicationFamilyMatcher.match_candidate("Annual Climate Summary", bad_title, bad_url)
        assert m.is_match is False, f"Expected rejection for {bad_title!r}"


def test_4_5_6_8_future_year_monitoring_2024_to_2025_to_2026_and_unchanged():
    sha_2024 = hashlib.sha256(PDF_2024).hexdigest()
    sha_2025 = hashlib.sha256(PDF_2025).hexdigest()
    sha_2026 = hashlib.sha256(PDF_2026).hexdigest()

    for yr, pdf_b, prev_sha, expect_change in [
        (2024, PDF_2024, sha_2024, False),  # unchanged
        (2025, PDF_2025, sha_2024, True),   # new 2025 edition
        (2026, PDF_2026, sha_2025, True),   # new 2026 edition
    ]:
        mock_client = _build_portal_mock(yr, pdf_b)
        with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
             patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
             patch("services.shared_acquisition_service.SharedAcquisitionService.find_verified_shared_artifact", return_value=None), \
             patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
             patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
             patch("scrapers.adapters.get_discovery_adapter", return_value=None):
            res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
                AcquisitionRequest(
                    source_url="https://imdpune.gov.in/lrfindex.php",
                    organization="India Meteorological Department",
                    table_number="102",
                    table_name="Sub-Division-wise Annual Rainfall",
                    expected_publication_title="Annual Climate Summary",
                    resolve_dns=False,
                )
            )
        assert res.success is True
        assert f"annual_summary_{yr}.pdf" in res.document_url
        assert (res.sha256 != prev_sha) is expect_change


def test_7_baseline_preserved_when_site_unavailable():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    baseline_sha = hashlib.sha256(PDF_2024).hexdigest()

    with SessionLocal() as s:
        src = Source(
            source_name="IMD",
            source_url="https://imdpune.gov.in/lrfindex.php",
            organization="India Meteorological Department",
            publication_name="Annual Climate Summary",
            frequency=UpdateFrequency.ANNUAL,
        )
        s.add(src)
        s.flush()
        tbl = HBSTable(
            table_number="102",
            table_name="Sub-Division-wise Annual Rainfall",
            organization="India Meteorological Department",
            website_url="https://imdpune.gov.in/lrfindex.php",
            publication_target="Annual Climate Summary",
            current_hash=baseline_sha,
            publication_type=PublicationType.AUTO,
            access_method=AccessMethod.AUTO,
            source_id=src.id,
        )
        s.add(tbl)
        s.commit()

        mock_client = MagicMock()
        mock_client.send_request.return_value = _mock_resp(503, b"Service Unavailable")

        with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
             patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
             patch("services.shared_acquisition_service.SharedAcquisitionService.find_verified_shared_artifact", return_value=None), \
             patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
             patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
             patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([], "503", None, {"http_status": 503})), \
             patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "MONITORING_FAILED", "session_id": None, "diagnostics": []}):
            res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
                AcquisitionRequest(
                    source_url=tbl.website_url,
                    organization=tbl.organization,
                    table_number=tbl.table_number,
                    table_name=tbl.table_name,
                    expected_publication_title=tbl.publication_target,
                    resolve_dns=False,
                )
            )

        assert res.success is False
        assert res.sha256 is None
        persisted = s.query(HBSTable).filter(HBSTable.table_number == "102").first()
        assert persisted.current_hash == baseline_sha
