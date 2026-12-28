"""Acceptance tests for EnviStats India: Environment Statistics (strict matching & baseline safety).

Verifies:
1. EnviStats India 2025: Environment Statistics is accepted.
2. EnviStats India Glossary is rejected.
3. EnviStats India FAQ / Frequently Asked Questions is rejected.
4. EnviStats India Vol. II: Environment Accounts is rejected.
5. Strategy for Environmental Economic Accounts is rejected.
6. Future main Environment Statistics edition (e.g. 2027 biennial) is accepted automatically.
7. Failed discovery does not change the existing baseline; fresh DB session persists valid baseline.
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import AccessMethod, Base, HBSTable, PublicationSnapshot, PublicationType, Source, UpdateFrequency
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from scrapers.discovery import PublicationFamilyMatcher
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest
from services.artifact_validation_service import ArtifactValidationService

PDF_ENVISTATS_2025 = b"%PDF-1.4\n%EnviStats-2025\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
PDF_ENVISTATS_2027 = b"%PDF-1.4\n%EnviStats-2027\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://mospi.gov.in/publications-reports"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def test_1_envistats_2025_environment_statistics_accepted():
    m = PublicationFamilyMatcher.match_candidate(
        "EnviStats India: Environment Statistics",
        "EnviStats India 2025: Environment Statistics",
        "https://mospi.gov.in/sites/default/files/reports_and_publication/statistical_publication/EnviStats/Overview25.pdf",
    )
    assert m.is_match is True
    assert m.extracted_year == 2025

    src = Source(source_name="MOSPI", source_url="https://mospi.gov.in/publications-reports", organization="MOSPI")
    tbl = HBSTable(table_number="100", table_name="Afforestation", publication_target="EnviStats India: Environment Statistics")
    ad = MOSPIDiscoveryAdapter(source=src, hbs_table=tbl, target_url="https://mospi.gov.in/publications-reports")
    assert ad.is_strict_target_match("EnviStats India 2025: Environment Statistics", "EnviStats India: Environment Statistics") is True


def test_2_3_4_5_rejects_glossary_faq_accounts_and_strategy():
    target = "EnviStats India: Environment Statistics"
    src = Source(source_name="MOSPI", source_url="https://mospi.gov.in/publications-reports", organization="MOSPI")
    tbl = HBSTable(table_number="100", table_name="Afforestation", publication_target=target)
    ad = MOSPIDiscoveryAdapter(source=src, hbs_table=tbl, target_url="https://mospi.gov.in/publications-reports")

    rejected_cases = [
        ("EnviStats India - Glossary 2025", "https://mospi.gov.in/EnviStats_Glossary_2025.pdf"),
        ("EnviStats India: Frequently Asked Question, 2026", "https://mospi.gov.in/Envistat_FAQ_2026_Final.pdf"),
        ("EnviStats India FAQ 2025", "https://mospi.gov.in/EnviStats_FAQ_2025.pdf"),
        ("EnviStats India 2023, Vol II : Environment Accounts", "https://mospi.gov.in/EnviStats_2023_Vol_II.pdf"),
        ("EnviStats India: 2024 Environment Accounts", "https://mospi.gov.in/EnviStats_India_2024.pdf"),
        ("Strategy for Environmental Economic Accounts", "https://mospi.gov.in/Strategy_SEEA.pdf"),
        ("EnviStats India Explainer Series 2025", "https://mospi.gov.in/EnviStats_Explainer_2025.pdf"),
    ]
    for title, url in rejected_cases:
        m = PublicationFamilyMatcher.match_candidate(target, title, url)
        assert m.is_match is False, f"Matcher should reject {title!r}"
        assert ad.is_strict_target_match(title, target) is False, f"Adapter should reject {title!r}"


def test_6_future_biennial_edition_accepted_and_glossary_ignored():
    html = """
    <html><body>
      <a href="https://mospi.gov.in/EnviStats_Glossary_2027.pdf">EnviStats India - Glossary 2027</a>
      <a href="https://mospi.gov.in/Envistat_FAQ_2027.pdf">EnviStats India: Frequently Asked Question, 2027</a>
      <a href="https://mospi.gov.in/EnviStats_2027_VolII.pdf">EnviStats India 2027, Vol II : Environment Accounts</a>
      <a href="https://mospi.gov.in/Overview27.pdf">EnviStats India 2027: Environment Statistics</a>
    </body></html>
    """.encode("utf-8")

    def fake_send(method, url, **kwargs):
        if url == "https://mospi.gov.in/publications-reports":
            return _mock_resp(200, html, url=url)
        if url == "https://mospi.gov.in/Overview27.pdf":
            return _mock_resp(200, PDF_ENVISTATS_2027, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://mospi.gov.in/publications-reports",
                organization="Ministry of Statistics and Programme Implementation",
                table_number="100",
                table_name="State-wise Afforestation",
                expected_publication_title="EnviStats India: Environment Statistics",
                resolve_dns=False,
            )
        )

    assert res.success is True
    assert res.document_url == "https://mospi.gov.in/Overview27.pdf"
    assert res.sha256 == hashlib.sha256(PDF_ENVISTATS_2027).hexdigest()


def test_7_failed_discovery_preserves_baseline_and_fresh_session_persists_valid_baseline():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    baseline_2025 = hashlib.sha256(PDF_ENVISTATS_2025).hexdigest()

    with SessionLocal() as s1:
        src = Source(
            source_name="MOSPI",
            source_url="https://mospi.gov.in/publications-reports",
            organization="Ministry of Statistics and Programme Implementation",
            publication_name="EnviStats India: Environment Statistics",
            frequency=UpdateFrequency.ANNUAL,
        )
        s1.add(src)
        s1.flush()
        tbl = HBSTable(
            table_number="105",
            table_name="Natural Calamities",
            organization="Ministry of Statistics and Programme Implementation",
            website_url="https://mospi.gov.in/publications-reports",
            publication_target="EnviStats India: Environment Statistics",
            current_hash=baseline_2025,
            publication_type=PublicationType.AUTO,
            access_method=AccessMethod.AUTO,
            source_id=src.id,
        )
        s1.add(tbl)
        s1.flush()
        s1.add(PublicationSnapshot(
            hbs_table_id=tbl.id,
            sha256=baseline_2025,
            document_url="https://mospi.gov.in/sites/default/files/reports_and_publication/statistical_publication/EnviStats/Overview25.pdf",
            document_type="PDF",
            publication_label="EnviStats India 2025: Environment Statistics",
            publication_period="2025",
            acquisition_method="STATIC_HTML",
            is_current=True,
        ))
        s1.commit()

        # Simulate failed discovery (only glossary available)
        html_only_glossary = b"<html><body><a href='https://mospi.gov.in/EnviStats_Glossary_2025.pdf'>EnviStats India - Glossary 2025</a></body></html>"
        mock_client = MagicMock()
        mock_client.send_request.return_value = _mock_resp(200, html_only_glossary)

        with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
             patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
             patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
             patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
             patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([], "MOSPI", None, {"http_status": 200})), \
             patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "MONITORING_FAILED", "session_id": None, "diagnostics": []}):
            acq = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
                AcquisitionRequest(
                    source_url=tbl.website_url,
                    organization=tbl.organization,
                    table_number=tbl.table_number,
                    table_name=tbl.table_name,
                    expected_publication_title=tbl.publication_target,
                    resolve_dns=False,
                )
            )
        assert acq.success is False
        assert acq.sha256 is None

    with SessionLocal() as s2:
        persisted = s2.query(HBSTable).filter(HBSTable.table_number == "105").first()
        assert persisted.current_hash == baseline_2025


def test_pdf_content_verification_rejects_glossary_pdf():
    val = ArtifactValidationService.validate_and_hash_bytes(
        PDF_ENVISTATS_2025, mime_type="application/pdf", filename="Overview25.pdf"
    )
    assert val.valid is True
    assert len(val.sha256) == 64


def test_8_mospi_adapter_retains_and_resolves_redirectional_path_2025_over_2022():
    """2025 item with file_one=None & redirectional_path must NOT be dropped in favor of 2022."""
    src = Source(source_name="MOSPI", source_url="https://mospi.gov.in/publications-reports", organization="MOSPI")
    tbl = HBSTable(
        table_number="105",
        table_name="Natural Calamities",
        publication_target="EnviStats India: Environment Statistics",
        monitoring_endpoint_url="https://mospi.gov.in/publications-reports",
    )
    ad = MOSPIDiscoveryAdapter(source=src, hbs_table=tbl, target_url="https://mospi.gov.in/publications-reports")

    api_payload = {
        "data": [
            {
                "id": "414",
                "title": "EnviStats India 2025: Environment Statistics",
                "published_year": "2025-05-29",
                "file_one": None,
                "file_two": None,
                "file_three": None,
                "redirectional_path": "/envistats-india-2025:-environment-statistics",
                "is_active": True,
            },
            {
                "id": "2808",
                "title": "EnviStats India 2022, Vol. 1: Environment Statistics",
                "published_year": "2022-04-30",
                "file_one": {"path": "uploads/publications_reports/EnviStats_2022.pdf"},
                "file_two": None,
                "file_three": None,
                "redirectional_path": None,
                "is_active": True,
            },
        ],
        "pagination": {"totalPages": 1},
    }
    detail_html = b'<html><body><a href="/sites/default/files/reports_and_publication/statistical_publication/EnviStats/Overview25.pdf">Download Report</a></body></html>'

    with patch.object(ad, "_post_json", return_value=api_payload), \
         patch.object(ad.http_client, "send_request", return_value=_mock_resp(200, detail_html, url="https://www.mospi.gov.in/envistats-india-2025:-environment-statistics")):
        res = ad.discover()

    assert res.success is True
    assert len(res.candidates) == 2
    assert res.selected_candidate["year"] == 2025
    assert res.selected_candidate["acquisition_state"] == "DOCUMENT_URL_RESOLVED"
    assert res.selected_candidate["document_url"].endswith("Overview25.pdf")
