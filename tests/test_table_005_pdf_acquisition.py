"""Regression and acceptance tests for Table 005 (SRS Maternal Mortality Bulletin PDF acquisition & validation)."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import MagicMock

import fitz
import pytest
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.api_scraper import APIScraper
from scrapers.source_access import SourceAccessManager
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def _make_valid_pdf_bytes(text: str = "SAMPLE REGISTRATION SYSTEM (SRS) SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA 2022-24") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _seed_table_005(db: Session) -> tuple[HBSTable, Source]:
    import uuid
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"Office of the Registrar General & Census Commissioner, India ({suffix})",
        publication_name="SRS Special Bulletin on Maternal Mortality",
        organization="Office of the Registrar General & Census Commissioner, India",
        source_url="https://censusindia.gov.in/census.website/data/srs",
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSMMB&sort_by=title&sort_order=desc&include_resources=true",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        table_number=f"005_{suffix}",
        table_name="State-wise Maternal Mortality Ratio",
        organization="Office of the Registrar General & Census Commissioner, India",
        website_url="https://censusindia.gov.in/census.website/data/srs",
        monitoring_endpoint_url="https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf",
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSMMB&sort_by=title&sort_order=desc&include_resources=true",
        publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA",
        publication_section="BULLETIN ON MATERNAL MORTALITY",
        publication_type=PublicationType.PDF,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
        source_id=src.id,
    )
    db.add(tbl)
    db.commit()
    db.refresh(tbl)
    db.refresh(src)
    return tbl, src


def _mock_nada_api_and_pdf(monkeypatch: pytest.MonkeyPatch, pdf_bytes: bytes, content_type: str = "application/octet-stream") -> None:
    api_payload = {
        "result": {
            "found": "1",
            "rows": [
                {
                    "id": "47151",
                    "type": "document",
                    "idno": "SRS_MMR_Bulletin_2022_2024",
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-SPECIAL BULLETIN ON  MATERNAL MORTALITY IN INDIA 2022-24",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/47151",
                    "changed": "2026-05-01",
                    "resources": [
                        {
                            "resource_id": "51395",
                            "title": "SRS_MMR_Bulletin_2022_2024.pdf",
                            "filename": "SRS_MMR_Bulletin_2022_2024.pdf",
                            "url": "https://censusindia.gov.in/nada/index.php/catalog/47151/download/51395/SRS_MMR_Bulletin_2022_2024.pdf",
                        }
                    ],
                }
            ],
        }
    }
    api_raw = json.dumps(api_payload).encode("utf-8")

    def fake_safe_request(self, url: str, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.url = url
        resp.elapsed.total_seconds.return_value = 0.05
        if "api/catalog/search" in url:
            resp.content = api_raw
            resp.headers = {"Content-Type": "application/json; charset=utf-8"}
        else:
            resp.content = pdf_bytes
            resp.headers = {"Content-Type": content_type}
        return resp

    monkeypatch.setattr(APIScraper, "safe_request", fake_safe_request)


def test_table_005_api_scraper_returns_actual_pdf_bytes_not_json(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify SourceAccessManager returns the downloaded PDF bytes rather than the NADA JSON catalog."""
    tbl, src = _seed_table_005(db_session)
    pdf_bytes = _make_valid_pdf_bytes()
    _mock_nada_api_and_pdf(monkeypatch, pdf_bytes)

    mgr = SourceAccessManager()
    res = mgr.access_source(src, hbs_table=tbl, endpoint_url=tbl.api_url, fallback_on_api_error=False)
    assert res.access_method_used == "API"
    assert res.raw_content == pdf_bytes
    assert res.raw_content.startswith(b"%PDF-")
    assert res.metadata is not None
    assert res.metadata.file_hash == hashlib.sha256(pdf_bytes).hexdigest()


def test_table_005_baseline_no_new_data_update_and_html_failure(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenarios 1-8: Baseline save, NO_NEW_DATA on identical bytes, UPDATED on new PDF, FAILED/INVALID_ARTIFACT on HTML preserving baseline."""
    tbl, src = _seed_table_005(db_session)
    pdf_v1 = _make_valid_pdf_bytes("SAMPLE REGISTRATION SYSTEM (SRS) SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA 2022-24 Edition 1")
    sha_v1 = hashlib.sha256(pdf_v1).hexdigest()

    notif_mock = MagicMock(spec=NotificationService)
    notif_mock.default_recipients = []
    svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_mock,
    )

    from services.shared_acquisition_service import SharedAcquisitionService
    shared_svc = SharedAcquisitionService.get_instance()

    # 1. Establish baseline
    shared_svc.clear_cycle_cache()
    _mock_nada_api_and_pdf(monkeypatch, pdf_v1)
    r1 = svc.monitor_hbs_table(tbl, src, source_cache={}, force_check=True)
    db_session.refresh(tbl)
    assert tbl.current_hash == sha_v1
    assert r1.comparison_result is not None

    # 2-5. Identical bytes -> NO_NEW_DATA & matching SHA-256
    shared_svc.clear_cycle_cache()
    r2 = svc.monitor_hbs_table(tbl, src, source_cache={}, force_check=True)
    db_session.refresh(tbl)
    assert r2.comparison_result is not None
    assert r2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert tbl.current_hash == sha_v1

    # 6. Changed valid PDF -> UPDATED (NEW_DATA_DETECTED) & new baseline saved
    shared_svc.clear_cycle_cache()
    pdf_v2 = _make_valid_pdf_bytes("SAMPLE REGISTRATION SYSTEM (SRS) SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA 2022-24 Edition 2")
    sha_v2 = hashlib.sha256(pdf_v2).hexdigest()
    assert sha_v2 != sha_v1
    _mock_nada_api_and_pdf(monkeypatch, pdf_v2)
    r3 = svc.monitor_hbs_table(tbl, src, source_cache={}, force_check=True)
    db_session.refresh(tbl)
    assert r3.comparison_result is not None
    assert r3.comparison_result.status == MonitoringStatus.UPDATED
    assert tbl.current_hash == sha_v2

    # 7-8. HTML error response -> INVALID_ARTIFACT (FAILED) and existing baseline (sha_v2) preserved
    shared_svc.clear_cycle_cache()
    html_err = b"<html><body><h1>503 Service Unavailable</h1></body></html>"
    _mock_nada_api_and_pdf(monkeypatch, html_err, content_type="text/html")
    r4 = svc.monitor_hbs_table(tbl, src, source_cache={}, force_check=True)
    db_session.refresh(tbl)
    assert r4.comparison_result is not None
    assert r4.comparison_result.status == MonitoringStatus.INVALID_ARTIFACT
    assert tbl.current_hash == sha_v2
