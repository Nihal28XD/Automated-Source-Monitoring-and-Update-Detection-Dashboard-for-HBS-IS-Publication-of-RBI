"""Regression tests for universal dynamic SPA and data dashboard acquisition."""

from __future__ import annotations

import json
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringState
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.dynamic_dashboard_service import (
    BrowserNetworkResponseCollector,
    CanonicalDatasetHasher,
    CapturedNetworkResponse,
    DashboardAcquisitionOrchestrator,
    DashboardDataExtractor,
    DashboardLifecycleState,
    DashboardSchemaValidator,
    DynamicDashboardDetector,
    PublicApiDiscoveryService,
    preserve_spa_url,
)
from services.onboarding_service import OnboardingService


def _fake_pw_response(url: str, body_obj, *, resource_type: str = "xhr", method: str = "GET", status: int = 200, ct: str = "application/json"):
    raw = json.dumps(body_obj).encode("utf-8") if not isinstance(body_obj, (bytes, bytearray)) else bytes(body_obj)
    return SimpleNamespace(
        url=url,
        status=status,
        headers={"content-type": ct},
        request=SimpleNamespace(resource_type=resource_type, method=method),
        body=lambda: raw,
    )


def test_preserve_spa_hash_and_history_routes():
    assert preserve_spa_url("https://sdgindiaindex.niti.gov.in/#/ranking") == "https://sdgindiaindex.niti.gov.in/#/ranking"
    assert preserve_spa_url("https://portal.example.org/app#!/dashboard?year=2025") == "https://portal.example.org/app#!/dashboard?year=2025"
    assert preserve_spa_url("https://static.example.org/reports/list.html#section2") == "https://static.example.org/reports/list.html"

    eng = UniversalDiscoveryEngine("https://sdgindiaindex.niti.gov.in/#/ranking")
    assert eng._normalize_canonical_url(eng.raw_url) == "https://sdgindiaindex.niti.gov.in/#/ranking"


def test_spa_detection_react_angular_vue_and_runtime_signals():
    ang = DynamicDashboardDetector.detect(
        "https://sdgindiaindex.niti.gov.in/#/ranking",
        html_text='<html><head><base href="/"></head><body><app-root ng-version="16.0.0"></app-root><script src="main.js"></script><script src="runtime.js"></script></body></html>',
        network_count=4,
    )
    assert ang.is_spa is True
    assert ang.has_hash_route is True
    assert ang.route_fragment == "/ranking"
    assert "Angular" in ang.frameworks_detected

    react = DynamicDashboardDetector.detect(
        "https://analytics.example.org/indicators",
        html_text='<html><body><div id="root"></div><script src="bundle.js"></script><script src="vendor.js"></script></body></html>',
        dom_metrics={"canvas_count": 2, "svg_chart_count": 1, "table_rows": 15},
    )
    assert react.is_spa is True
    assert "React" in react.frameworks_detected
    assert "chart_visualizations" in react.signals

    vue = DynamicDashboardDetector.detect(
        "https://trade.example.org/dashboard",
        html_text='<html><body><div id="app" data-v-1234></div><script src="app.js"></script><script src="chunk.js"></script></body></html>',
    )
    assert vue.is_spa is True
    assert "Vue" in vue.frameworks_detected


def test_react_fetch_and_angular_xhr_dashboards_extracted_and_hashed():
    # 1. React SPA + Fetch JSON API
    c_react = BrowserNetworkResponseCollector("https://climate-dashboard.example.org/emissions")
    c_react.on_playwright_response(
        _fake_pw_response(
            "https://climate-dashboard.example.org/api/v1/emissions?year=2024",
            {
                "data": [
                    {"state": "Kerala", "score": 79, "rank": 1, "timestamp": "2026-01-01T00:00:00Z"},
                    {"state": "Tamil Nadu", "score": 78, "rank": 2, "timestamp": "2026-01-01T00:00:00Z"},
                ]
            },
            resource_type="fetch",
        )
    )
    res_react = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://climate-dashboard.example.org/emissions",
        target_title="Climate Emissions Dashboard",
        html_text='<div id="root"></div><script src="a.js"></script><script src="b.js"></script>',
        dom_text="Climate Emissions Dashboard 2023-24 Kerala 79",
        collector=c_react,
    )
    assert res_react.success is True
    assert res_react.artifact_type == "DYNAMIC_DASHBOARD_DATASET"
    assert res_react.dataset is not None and res_react.dataset.record_count == 2
    assert res_react.dataset.reporting_period == "2023-24"
    assert res_react.canonical_sha256 is not None and len(res_react.canonical_sha256) == 64
    assert DashboardLifecycleState.PUBLIC_API_DISCOVERED.value in res_react.lifecycle_history

    # 2. Angular SPA + XHR + hash route
    c_ang = BrowserNetworkResponseCollector("https://trade-portal.example.gov.in/#/ranking")
    c_ang.on_playwright_response(
        _fake_pw_response(
            "https://trade-portal.example.gov.in/api/dashboard/periods",
            ["2025", "2024", "2023"],
            resource_type="xhr",
        )
    )
    c_ang.on_playwright_response(
        _fake_pw_response(
            "https://trade-portal.example.gov.in/api/dashboard/scores/2024",
            [
                {"area_name": "Maharashtra", "area_code": "IND027", "chartdata": [{"name": "Goal 1", "value": "73"}]},
                {"area_name": "Gujarat", "area_code": "IND024", "chartdata": [{"name": "Goal 1", "value": "74"}]},
            ],
            resource_type="xhr",
        )
    )
    res_ang = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://trade-portal.example.gov.in/#/ranking",
        target_title="Trade Index",
        html_text='<app-root ng-version="16"></app-root><script src="main.js"></script><script src="poly.js"></script>',
        dom_text="Trade Index 2024-25 Maharashtra 73 Gujarat 74",
        collector=c_ang,
    )
    assert res_ang.success is True
    assert res_ang.dataset is not None and res_ang.dataset.record_count == 2
    assert res_ang.dataset.publication_year == 2024
    assert len(res_ang.canonical_sha256 or "") == 64


def test_vue_embedded_json_and_schema_validation():
    c_vue = BrowserNetworkResponseCollector("https://macro.example.org/dashboard")
    html = """
    <html><body>
      <div id="app" data-v-app>Macro Dashboard 2024-25</div>
      <script id="state" type="application/json">
        {"records": [{"indicator": "GDP Growth", "value": 7.2, "year": "2024-25"}, {"indicator": "CPI", "value": 4.8, "year": "2024-25"}]}
      </script>
      <script src="app.js"></script><script src="vendor.js"></script>
    </body></html>
    """
    res = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://macro.example.org/dashboard",
        target_title="Macro Dashboard",
        html_text=html,
        dom_text="Macro Dashboard 2024-25",
        collector=c_vue,
    )
    assert res.success is True
    assert res.dataset is not None and res.dataset.source_kind == "EMBEDDED_JSON"
    assert res.dataset.record_count == 2

    # Invalid/non-metric JSON is rejected
    bad_ds = DashboardDataExtractor.extract(
        CapturedNetworkResponse(
            request_url="https://macro.example.org/api/labels",
            http_method="GET",
            status_code=200,
            content_type="application/json",
            response_size=40,
            json_payload=[{"label": "foo"}, {"label": "bar"}],
        ),
        title="Labels",
    )
    val = DashboardSchemaValidator.validate(bad_ds)
    assert val.valid is False


def test_canonical_hasher_determinism_and_volatile_field_exclusion():
    c1 = BrowserNetworkResponseCollector("https://dash.example.org/#/ranking")
    c1.on_playwright_response(
        _fake_pw_response(
            "https://dash.example.org/api/data",
            [
                {"area": "State B", "score": 65.0, "timestamp": "2026-01-01T10:00:00Z", "request_id": "req-1"},
                {"area": "State A", "score": 79, "timestamp": "2026-01-01T10:00:00Z", "request_id": "req-1"},
            ],
        )
    )
    c2 = BrowserNetworkResponseCollector("https://dash.example.org/#/ranking")
    c2.on_playwright_response(
        _fake_pw_response(
            "https://dash.example.org/api/data",
            [
                {"request_id": "req-999", "score": 79.0, "area": "State A", "timestamp": "2026-12-01T15:30:00Z"},
                {"request_id": "req-999", "score": 65, "area": "State B", "timestamp": "2026-12-01T15:30:00Z"},
            ],
        )
    )
    r1 = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://dash.example.org/#/ranking",
        target_title="Dash",
        html_text="",
        dom_text="2023-24",
        collector=c1,
    )
    r2 = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://dash.example.org/#/ranking",
        target_title="Dash",
        html_text="",
        dom_text="2023-24",
        collector=c2,
    )
    assert r1.canonical_sha256 == r2.canonical_sha256

    # Changing a ranking value changes the hash
    c3 = BrowserNetworkResponseCollector("https://dash.example.org/#/ranking")
    c3.on_playwright_response(
        _fake_pw_response(
            "https://dash.example.org/api/data",
            [
                {"area": "State A", "score": 81},
                {"area": "State B", "score": 65},
            ],
        )
    )
    r3 = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://dash.example.org/#/ranking",
        target_title="Dash",
        html_text="",
        dom_text="2023-24",
        collector=c3,
    )
    assert r3.canonical_sha256 != r1.canonical_sha256


def test_network_collector_skips_sensitive_urls():
    c = BrowserNetworkResponseCollector("https://dash.example.org/")
    c.on_playwright_response(_fake_pw_response("https://dash.example.org/api/auth?token=secret123", {"ok": True}))
    c.on_playwright_response(_fake_pw_response("https://dash.example.org/api/public?state=KL", [{"score": 79}]))
    assert len(c.responses) == 1
    assert "state=KL" in c.responses[0].request_url
    assert c.responses[0].request_params == {"state": "KL"}


def test_fresh_db_persistence_for_dynamic_dashboard_dataset():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    sha = "c" * 64
    with SessionLocal() as s1:
        ok, msg, saved = OnboardingService.save_onboarded_table(
            s1,
            {
                "table_number": "999",
                "table_name": "SDG India Index",
                "organization": "NITI Aayog",
                "source_url": "https://sdgindiaindex.niti.gov.in/#/ranking",
                "website_url": "https://sdgindiaindex.niti.gov.in/#/ranking",
                "monitoring_endpoint_url": "https://sdgindiaindex.niti.gov.in/api//dashboard/getDataOfAllAreasWithCountry/2021",
                "publication_target": "SDG India Index",
                "publication_type": "API",
                "access_method": "AUTO",
                "frequency": "ANNUAL",
            },
            initial_snapshot={
                "title": "SDG India Index and Dashboard",
                "document_url": "https://sdgindiaindex.niti.gov.in/api//dashboard/getDataOfAllAreasWithCountry/2021",
                "format": "JSON",
                "publication_period": "2023-24",
                "publication_year": 2023,
                "file_size": 42000,
                "sha256": sha,
                "validation_status": "VALID",
                "acquisition_method": "BROWSER_API_INTERCEPTION",
                "raw_metadata": {"artifact_type": "DYNAMIC_DASHBOARD_DATASET"},
            },
        )
        assert ok is True, msg
        s1.commit()

    # Fresh session confirms persistence
    with SessionLocal() as s2:
        tbl = s2.scalar(select(HBSTable).where(HBSTable.table_number == "999"))
        assert tbl is not None
        assert tbl.current_hash == sha
        assert tbl.reporting_period == "2023-24"
        assert tbl.website_url == "https://sdgindiaindex.niti.gov.in/#/ranking"
        m_state = s2.scalar(select(MonitoringState).where(MonitoringState.table_number == "999"))
        assert m_state is not None and m_state.current_sha256 == sha
