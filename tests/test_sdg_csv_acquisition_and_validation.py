"""Tests for Table 106 (SDG India Index) CSV acquisition, validation, and baseline behavior."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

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
from scrapers.adapters.sdg_adapter import (
    SDGIndiaIndexAdapter,
    _extract_sdg_period_and_validate_csv,
)
from scrapers.publication_listing_scraper import validate_document_artifact
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


VALID_SDG_CSV_BYTES = (
    b"\xef\xbb\xbfComposite\r\n\r\n"
    b'AREA,"2023-24","2020"\r\n'
    b'"India","71","66"\r\n'
    b'"Kerala","79","75"\r\n'
    b'"Uttarakhand","79","72"\r\n'
)

CHANGED_SDG_CSV_SAME_PERIOD_BYTES = (
    b"\xef\xbb\xbfComposite\r\n\r\n"
    b'AREA,"2023-24","2020"\r\n'
    b'"India","72","66"\r\n'
    b'"Kerala","80","75"\r\n'
    b'"Uttarakhand","79","72"\r\n'
)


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


def _seed_table_106(db: Session, baseline_hash: str | None = None) -> tuple[Source, HBSTable]:
    src = Source(
        source_name="Niti Aayog",
        source_url="https://sdgindiaindex.niti.gov.in/#/ranking",
        organization="Niti Aayog",
        publication_name="SDG India Index",
        publication_type="AUTO",
        access_method=AccessMethod.AUTO,
        frequency="DAILY",
        active=True,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        table_number="106",
        table_name="State-wise Sustainable Development Goals (SDGs) Score",
        organization="Niti Aayog",
        source_id=src.id,
        website_url="https://sdgindiaindex.niti.gov.in/#/ranking",
        monitoring_endpoint_url="https://sdgindiaindex.niti.gov.in/#/ranking",
        publication_target="SDG India Index",
        publication_name="SDG India Index",
        publication_title="SDG India Index",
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
                table_number="106",
                current_sha256=baseline_hash,
            )
        )
    db.commit()
    return src, tbl


# ---------------------------------------------------------------------------
# 1. CSV vs JSON / XML / HTML / Malformed Format Validation Tests
# ---------------------------------------------------------------------------


def test_valid_csv_as_text_csv() -> None:
    ok, fmt, err = validate_document_artifact(
        VALID_SDG_CSV_BYTES,
        mime_type="text/csv; charset=utf-8",
        filename="India_SDG_Index_State_Rank_Data_2023-24.csv",
    )
    assert ok is True
    assert fmt == "CSV"
    assert err is None


def test_valid_csv_as_text_plain() -> None:
    ok, fmt, err = validate_document_artifact(
        VALID_SDG_CSV_BYTES,
        mime_type="text/plain",
        filename="export.txt",
    )
    assert ok is True
    assert fmt == "CSV"
    assert err is None


def test_reject_json_api_response_even_with_csv_extension_or_text_plain() -> None:
    json_payload = b'{"data": [{"area": "Kerala", "score": 79},\n {"area": "India", "score": 71}]}'
    for mime, fname in [
        ("application/json", "ranking.json"),
        ("text/plain", "ranking.csv"),
        ("text/csv", "India_SDG_Index_State_Rank_Data_2023-24.csv"),
    ]:
        ok, fmt, err = validate_document_artifact(json_payload, mime_type=mime, filename=fname)
        assert ok is False
        assert fmt == "UNSUPPORTED_FORMAT"
        assert "text/XML/JSON" in (err or "")


def test_reject_xml_response() -> None:
    xml_payload = b'<?xml version="1.0" encoding="UTF-8"?><ranking><state name="Kerala" score="79"/></ranking>'
    for mime, fname in [
        ("application/xml", "ranking.xml"),
        ("text/xml", "ranking.csv"),
    ]:
        ok, fmt, err = validate_document_artifact(xml_payload, mime_type=mime, filename=fname)
        assert ok is False
        assert fmt == "UNSUPPORTED_FORMAT"
        assert "text/XML/JSON" in (err or "")


def test_reject_html_dashboard_response() -> None:
    html_payload = b"<!doctype html><html><head><title>SDG India Index</title></head><body><app-root></app-root></body></html>"
    ok, fmt, err = validate_document_artifact(
        html_payload,
        mime_type="text/html; charset=utf-8",
        filename="ranking.html",
    )
    assert ok is False
    assert fmt == "HTML"


def test_reject_empty_or_malformed_csv() -> None:
    # Empty 0 bytes
    ok_empty, fmt_empty, _ = validate_document_artifact(b"", mime_type="text/csv", filename="data.csv")
    assert ok_empty is False
    assert fmt_empty == "EMPTY"

    # Single-column non-tabular text disguised as .csv
    ok_single, fmt_single, _ = validate_document_artifact(
        b"HeaderOnly\nSingleValue\nAnotherLine\n",
        mime_type="text/csv",
        filename="bad.csv",
    )
    assert ok_single is False
    assert fmt_single == "INVALID_CSV"

    # Plain prose with commas in text/plain should not be accepted as CSV
    ok_prose, fmt_prose, _ = validate_document_artifact(
        b"Service unavailable, please retry later.\nThank you for your patience.\n",
        mime_type="text/plain",
        filename="notice.txt",
    )
    assert ok_prose is False
    assert fmt_prose == "UNSUPPORTED_FORMAT"


def test_sdg_relevance_and_dynamic_period_extraction() -> None:
    future_csv = (
        b'AREA,"2025-26","2023-24"\r\n'
        b'"India","74","71"\r\n'
        b'"Kerala","82","79"\r\n'
    )
    ok, period, rows, cols, _ = _extract_sdg_period_and_validate_csv(
        future_csv,
        filename="India_SDG_Index_State_Rank_Data_2025-26.csv",
    )
    assert ok is True
    assert period == "2025-26"
    assert rows == 3
    assert cols == 3


# ---------------------------------------------------------------------------
# 2. End-to-End Monitoring Behavior (Changed Content & Baseline Preservation)
# ---------------------------------------------------------------------------


def test_sdg_changed_csv_content_same_period_triggers_update(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_hash = hashlib.sha256(VALID_SDG_CSV_BYTES).hexdigest()
    src, tbl = _seed_table_106(db_session, baseline_hash=old_hash)

    def fake_discover(self: SDGIndiaIndexAdapter) -> DiscoveryResult:
        new_hash = hashlib.sha256(CHANGED_SDG_CSV_SAME_PERIOD_BYTES).hexdigest()
        cand = {
            "title": "SDG India Index (2023-24)",
            "document_url": "https://sdgindiaindex.niti.gov.in/#/ranking",
            "url": "https://sdgindiaindex.niti.gov.in/#/ranking",
            "file_name": "India_SDG_Index_State_Rank_Data_2023-24.csv",
            "content_type": "text/csv",
            "artifact_type": "CSV",
            "file_hash": new_hash,
            "file_size": len(CHANGED_SDG_CSV_SAME_PERIOD_BYTES),
            "period": "2023-24",
            "year": 2024,
            "end_year": 2024,
        }
        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[cand],
            selected_candidate=cand,
            document_url="https://sdgindiaindex.niti.gov.in/#/ranking",
            raw_content=CHANGED_SDG_CSV_SAME_PERIOD_BYTES,
            discovery_method="BROWSER_DOWNLOAD",
        )

    monkeypatch.setattr(SDGIndiaIndexAdapter, "discover", fake_discover)

    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]
    notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0, duplicate_skipped=False)
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )

    result = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)
    assert result.status == MonitoringStatus.UPDATED
    assert result.comparison_result is not None
    assert result.comparison_result.status == MonitoringStatus.UPDATED

    db_session.refresh(tbl)
    expected_new_hash = hashlib.sha256(CHANGED_SDG_CSV_SAME_PERIOD_BYTES).hexdigest()
    assert tbl.current_hash == expected_new_hash


def test_sdg_failed_acquisition_preserves_baseline_and_skips_notification(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_hash = hashlib.sha256(VALID_SDG_CSV_BYTES).hexdigest()
    src, tbl = _seed_table_106(db_session, baseline_hash=baseline_hash)

    def fake_discover_fail(self: SDGIndiaIndexAdapter) -> DiscoveryResult:
        return DiscoveryResult(
            success=False,
            status="ERROR",
            remarks="SDG India Index CSV acquisition failed: browser download timeout.",
            discovery_method="BROWSER_DOWNLOAD",
        )

    monkeypatch.setattr(SDGIndiaIndexAdapter, "discover", fake_discover_fail)

    notif_svc = MagicMock(spec=NotificationService)
    notif_svc.default_recipients = ["test@example.com"]
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )

    result = mon_svc.monitor_hbs_table(hbs_table=tbl, source=src, force_check=True)
    assert result.status not in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.UPDATED)
    assert result.comparison_result is None or result.comparison_result.status != MonitoringStatus.UPDATED

    db_session.refresh(tbl)
    assert tbl.current_hash == baseline_hash
    state = db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
    assert state is not None and state.current_sha256 == baseline_hash
    notif_svc.send_publication_alert.assert_not_called()
    assert db_session.query(NotificationLog).count() == 0
