"""Regression tests for Table 144 (MoRTH Annual Reports) latest-edition discovery & baseline."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List
from unittest.mock import MagicMock

import fitz
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    Source,
)
from scrapers.adapters.base_adapter import DiscoveryResult
from scrapers.adapters.morth_adapter import MoRTHDiscoveryAdapter
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def _make_pdf_bytes(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


PDF_2025_26_V1 = _make_pdf_bytes("MoRTH Annual Report 2025-26 English Version 1")
PDF_2025_26_V2 = _make_pdf_bytes("MoRTH Annual Report 2025-26 English Revised Version 2")
PDF_2023_24 = _make_pdf_bytes("MoRTH Annual Report 2023-24 English")


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes = b"",
        headers: OptionalDict = None,
    ) -> None:
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = headers or {}

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("No JSON")
        return self._json


OptionalDict = Dict[str, str] | None


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def _seed_table_144(db: Session, baseline_hash: str | None = None) -> tuple[Source, HBSTable]:
    src = Source(
        source_name="Ministry of Road Transport and Highways",
        source_url="https://morth.gov.in/#/documents/reports/details/Annual%20Reports",
        organization="Ministry of Road Transport and Highways",
        publication_name="Annual Report of Ministry of Road Transport and Highways",
        publication_type="AUTO",
        access_method=AccessMethod.AUTO,
        frequency="DAILY",
        active=True,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        table_number="144",
        table_name="State-wise Length of National Highways",
        organization="Ministry of Road Transport and Highways",
        source_id=src.id,
        website_url="https://morth.gov.in/#/documents/reports/details/Annual%20Reports",
        monitoring_endpoint_url="https://morth.gov.in/#/documents/reports/details/Annual%20Reports",
        publication_target="Annual Report of Ministry of Road Transport and Highways",
        publication_name="Annual Report of Ministry of Road Transport and Highways",
        publication_title="Annual Report of Ministry of Road Transport and Highways",
        publication_section="Annual Reports",
        preferred_language="English",
        access_method=AccessMethod.AUTO,
        frequency="DAILY",
        active=True,
        current_hash=baseline_hash,
    )
    db.add(tbl)
    db.flush()

    if baseline_hash:
        db.add(
            MonitoringState(
                table_id=tbl.id,
                table_number="144",
                current_sha256=baseline_hash,
            )
        )
    db.commit()
    return src, tbl


def test_1_reverse_order_api_selects_2025_2026(db_session: Session) -> None:
    src, tbl = _seed_table_144(db_session)
    mock_http = MagicMock()

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        if "api/documents/" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2023-24",
                            "file": "documents/uploaded/AR_2023-24.pdf",
                            "published_date": "2024-01-01",
                        },
                        {
                            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
                            "file": "documents/uploaded/RTH Annual Report English.pdf",
                            "published_date": "2026-03-30",
                        },
                    ],
                    "pagination": {"total_files": 2},
                }
            )
        if "RTH Annual Report English.pdf" in url:
            return _FakeResponse(content=PDF_2025_26_V1, headers={"Content-Type": "application/pdf"})
        return _FakeResponse(content=PDF_2023_24, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["period"] == "2025-2026"
    assert "RTH Annual Report English.pdf" in res.document_url
    assert res.selected_candidate["file_hash"] == hashlib.sha256(PDF_2025_26_V1).hexdigest()


def test_2_multiple_years_and_languages_prefers_latest_english(db_session: Session) -> None:
    src, tbl = _seed_table_144(db_session)
    mock_http = MagicMock()

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        if "api/documents/" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (hindi)",
                            "file": "documents/uploaded/RTH Hindi Annual Report Final.pdf",
                            "published_date": "2026-03-30",
                        },
                        {
                            "title": "Annual Report 2024-25",
                            "file": "documents/uploaded/Annual-Report-2024-25.pdf",
                            "published_date": "2025-02-01",
                        },
                        {
                            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
                            "file": "documents/uploaded/RTH Annual Report English.pdf",
                            "published_date": "2026-03-30",
                        },
                    ],
                    "pagination": {"total_files": 3},
                }
            )
        return _FakeResponse(content=PDF_2025_26_V1, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["language"] == "English"
    assert res.selected_candidate["period"] == "2025-2026"
    assert "Hindi" not in res.document_url


@pytest.mark.parametrize(
    "variant_title",
    [
        "Annual Report 2025-2026 (English)",
        "Annual Report 2025\u20132026 (English)",
        "Annual Report 2025-26 (English)",
        "Annual Report FY 2025-26 (English)",
    ],
)
def test_3_newest_edition_selected_across_year_variants(db_session: Session, variant_title: str) -> None:
    src, tbl = _seed_table_144(db_session)
    mock_http = MagicMock()

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        if "api/documents/" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2023-24",
                            "file": "documents/uploaded/AR_2023-24.pdf",
                            "published_date": "2026-04-01",  # newer upload date on older edition must not win
                        },
                        {
                            "title": variant_title,
                            "file": "documents/uploaded/RTH_Latest.pdf",
                            "published_date": "2026-03-30",
                        },
                    ],
                    "pagination": {"total_files": 2},
                }
            )
        return _FakeResponse(content=PDF_2025_26_V1, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["period"] == "2025-2026"
    assert "RTH_Latest.pdf" in res.document_url


def test_4_latest_edition_discovered_through_pagination(db_session: Session) -> None:
    src, tbl = _seed_table_144(db_session)
    mock_http = MagicMock()

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        if "page=2" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
                            "file": "documents/uploaded/RTH_Page2_2025_26.pdf",
                            "published_date": "2026-03-30",
                        }
                    ],
                    "pagination": {"current_page": 2, "last_page": 2, "total_files": 2},
                }
            )
        if "api/documents/" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2023-24",
                            "file": "documents/uploaded/AR_2023-24.pdf",
                            "published_date": "2024-01-01",
                        }
                    ],
                    "pagination": {"current_page": 1, "last_page": 2, "total_files": 2},
                }
            )
        return _FakeResponse(content=PDF_2025_26_V1, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()

    assert res.success is True
    assert res.selected_candidate is not None
    assert res.selected_candidate["period"] == "2025-2026"
    assert "RTH_Page2_2025_26.pdf" in res.document_url


def test_5_latest_edition_download_failure_does_not_fallback_to_older(db_session: Session) -> None:
    src, tbl = _seed_table_144(db_session)
    mock_http = MagicMock()

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        if "api/documents/" in url:
            return _FakeResponse(
                json_data={
                    "data": [
                        {
                            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
                            "file": "documents/uploaded/RTH_2025_26.pdf",
                            "published_date": "2026-03-30",
                        },
                        {
                            "title": "Annual Report 2023-24",
                            "file": "documents/uploaded/AR_2023-24.pdf",
                            "published_date": "2024-01-01",
                        },
                    ],
                    "pagination": {"total_files": 2},
                }
            )
        if "RTH_2025_26.pdf" in url:
            return _FakeResponse(status_code=503, content=b"")
        return _FakeResponse(content=PDF_2023_24, headers={"Content-Type": "application/pdf"})

    mock_http.get.side_effect = fake_get
    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()

    assert res.success is False
    assert res.status == "SOURCE_UNAVAILABLE"
    assert "refusing fallback to older edition" in (res.remarks or "")


def test_6_same_year_revised_pdf_triggers_update(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1_hash = hashlib.sha256(PDF_2025_26_V1).hexdigest()
    src, tbl = _seed_table_144(db_session, baseline_hash=v1_hash)

    def fake_discover(self: MoRTHDiscoveryAdapter) -> DiscoveryResult:
        v2_hash = hashlib.sha256(PDF_2025_26_V2).hexdigest()
        cand = {
            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
            "document_url": "https://morth.gov.in/backend/documents/uploaded/RTH Annual Report English.pdf",
            "url": "https://morth.gov.in/backend/documents/uploaded/RTH Annual Report English.pdf",
            "file_name": "RTH Annual Report English.pdf",
            "content_type": "application/pdf",
            "artifact_type": "PDF",
            "file_hash": v2_hash,
            "file_size": len(PDF_2025_26_V2),
            "period": "2025-2026",
            "year": 2026,
            "end_year": 2026,
        }
        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[cand],
            selected_candidate=cand,
            document_url=cand["document_url"],
            raw_content=PDF_2025_26_V2,
            discovery_method="MORTH_DYNAMIC_ADAPTER",
        )

    monkeypatch.setattr(MoRTHDiscoveryAdapter, "discover", fake_discover)
    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]
    notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0, duplicate_skipped=False)

    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )
    res = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)

    assert res.status == MonitoringStatus.UPDATED
    db_session.refresh(tbl)
    assert tbl.current_hash == hashlib.sha256(PDF_2025_26_V2).hexdigest()


def test_7_failed_acquisition_preserves_existing_baseline(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1_hash = hashlib.sha256(PDF_2025_26_V1).hexdigest()
    src, tbl = _seed_table_144(db_session, baseline_hash=v1_hash)

    def fake_discover_fail(self: MoRTHDiscoveryAdapter) -> DiscoveryResult:
        return DiscoveryResult(
            success=False,
            status="SOURCE_UNAVAILABLE",
            remarks="SOURCE_UNAVAILABLE: HTTP 503 downloading latest edition; refusing fallback to older edition.",
            discovery_method="MORTH_DYNAMIC_ADAPTER",
        )

    monkeypatch.setattr(MoRTHDiscoveryAdapter, "discover", fake_discover_fail)
    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]

    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )
    res = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)

    assert res.status not in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.UPDATED)
    db_session.refresh(tbl)
    assert tbl.current_hash == v1_hash
    state = db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
    assert state is not None and state.current_sha256 == v1_hash
    notif_svc.send_publication_alert.assert_not_called()
    assert db_session.query(NotificationLog).count() == 0


def test_8_no_newer_edition_returns_no_new_data(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v1_hash = hashlib.sha256(PDF_2025_26_V1).hexdigest()
    src, tbl = _seed_table_144(db_session, baseline_hash=v1_hash)

    def fake_discover_same(self: MoRTHDiscoveryAdapter) -> DiscoveryResult:
        cand = {
            "title": "Annual Report 2025-26 of Ministry of Road Transport and Highways (English)",
            "document_url": "https://morth.gov.in/backend/documents/uploaded/RTH Annual Report English.pdf",
            "url": "https://morth.gov.in/backend/documents/uploaded/RTH Annual Report English.pdf",
            "file_name": "RTH Annual Report English.pdf",
            "content_type": "application/pdf",
            "artifact_type": "PDF",
            "file_hash": v1_hash,
            "file_size": len(PDF_2025_26_V1),
            "period": "2025-2026",
            "year": 2026,
            "end_year": 2026,
        }
        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[cand],
            selected_candidate=cand,
            document_url=cand["document_url"],
            raw_content=PDF_2025_26_V1,
            discovery_method="MORTH_DYNAMIC_ADAPTER",
        )

    monkeypatch.setattr(MoRTHDiscoveryAdapter, "discover", fake_discover_same)
    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]

    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )
    res = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)

    assert res.status == MonitoringStatus.NO_NEW_DATA
    db_session.refresh(tbl)
    assert tbl.current_hash == v1_hash
    notif_svc.send_publication_alert.assert_not_called()
