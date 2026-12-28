"""Regression tests for Publication Keywords as optional exact dataset filters (UPAg & central discovery)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, Source
from scrapers.adapters.upag_adapter import (
    UPAgDiscoveryAdapter,
    UPAgFilterConfig,
    normalize_upag_dataset,
)
from scrapers.keyword_resolver import (
    PublicationKeywordResolver,
    validate_candidate_dimensions,
    validate_source_organization_consistency,
)
from scrapers.universal_discovery import DiscoveredCandidate, UniversalDiscoveryEngine
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.monitor_service import MonitorService
from services.onboarding_service import OnboardingService
from services.shared_acquisition_service import SharedAcquisitionService


def _make_csv(crop: str, metric: str, season: str = "Total", year: str = "2026-27", factor: float = 1.0) -> bytes:
    unit = "Lakh Ha" if metric == "Area" else ("Kg/Ha" if metric == "Yield" else "Lakh Tonnes")
    return (
        f"cropname,statename,cropyear,seasonname,{metric} ({unit}),majorcrops,Source\n"
        f"{crop},Rajasthan,{year},{season},{85.2 * factor:.2f},\"\",DA&FW\n"
        f"{crop},Madhya Pradesh,{year},{season},{72.4 * factor:.2f},\"\",DA&FW\n"
        f"{crop},Gujarat,{year},{season},{61.1 * factor:.2f},\"\",DA&FW\n"
        f"{crop},Maharashtra,{year},{season},{54.0 * factor:.2f},\"\",DA&FW\n"
        f"{crop},Uttar Pradesh,{year},{season},{18.3 * factor:.2f},\"\",DA&FW\n"
        f"{crop},All India,{year},{season},{380.5 * factor:.2f},\"\",DA&FW\n"
    ).encode("utf-8")


def _fake_dash_post(url, json=None, headers=None, timeout=25):
    state = {item["id"]: item["value"] for item in (json or {}).get("state", []) if "id" in item}
    crop = state.get("area-proc-dash-crop-select", "Rice")
    metric = state.get("area-proc-dash-metric-select", "Yield")
    season = state.get("area-proc-dash-season-select", "Total")
    yr_int = state.get("area-proc-dash-year-slider", 2026)
    yr_str = f"{yr_int}-{str(yr_int + 1)[-2:]}"
    csv_bytes = _make_csv(crop=crop, metric=metric, season=season, year=yr_str)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "response": {
            "area-proc-dash-tab2-map-download": {
                "data": {"content": csv_bytes.decode("utf-8"), "filename": "Area_Productivity_map.csv"}
            }
        }
    }
    return resp


# 1-6: UPAg metric selection via publication_keywords
@pytest.mark.parametrize(
    "pub_title,table_name,keyword,expected_crop,expected_metric",
    [
        ("Total Oilseeds", "State-wise Production of Non-Foodgrains - Oilseeds", "area", "Total Oil Seeds", "Area"),
        ("Total Oilseeds", "State-wise Production of Non-Foodgrains - Oilseeds", "production", "Total Oil Seeds", "Production"),
        ("Total Oilseeds", "State-wise Production of Non-Foodgrains - Oilseeds", "yield", "Total Oil Seeds", "Yield"),
        ("Rice", "State-wise Estimates of Yield - Rice", "production", "Rice", "Production"),
        ("Wheat", "State-wise Production of Foodgrains - Wheat", "yield", "Wheat", "Yield"),
        ("Raw Jute & Mesta", "State-wise Production of Non-Foodgrains - Raw Jute & Mesta", "production", "Jute & Mesta", "Production"),
    ],
)
def test_01_06_upag_metric_selection_from_keywords(pub_title, table_name, keyword, expected_crop, expected_metric):
    # Even if stale dashboard_parameters had another metric, keyword must win
    stale_params = json.dumps({"crop": expected_crop, "metric": "Yield" if expected_metric != "Yield" else "Area"})
    src = Source(source_url="https://upag.gov.in/area-productivity", organization="Unified Portal for Agricultural Statistics")
    tbl = HBSTable(
        table_number="063",
        table_name=table_name,
        publication_target=pub_title,
        publication_keywords=keyword,
        monitoring_endpoint_url="https://upag.gov.in/area-productivity",
        dashboard_parameters=stale_params,
    )
    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl)
    filters = adapter.resolve_filters()
    assert filters.crop == expected_crop
    assert filters.metric == expected_metric

    with patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=_fake_dash_post):
        eng = UniversalDiscoveryEngine(
            url="https://upag.gov.in/area-productivity",
            mode="monitor_specific",
            target_publication=pub_title,
            table_name=table_name,
            publication_keywords=keyword,
            organization="Unified Portal for Agricultural Statistics",
        )
        res = eng.inspect()
        assert res.status == "SUCCESS"
        assert res.selected_candidate is not None
        assert f"({expected_metric}," in res.selected_candidate.title
        assert res.selected_candidate.raw_metadata["effective_filters"]["metric"] == expected_metric


# Loose words must NOT falsely resolve as exact metric aliases
def test_keyword_resolver_no_loose_fuzzy_matching():
    dims = PublicationKeywordResolver.resolve("Total Oilseeds", "productive, produce")
    assert dims.metric is None
    assert dims.textual_keywords == ["productive", "produce"]


# 7-12: Wrong candidate rejection (metric, crop, year, season)
def test_07_09_wrong_metric_candidate_rejected_with_clear_error():
    eng = UniversalDiscoveryEngine(
        url="https://upag.gov.in/area-productivity",
        mode="monitor_specific",
        target_publication="Total Oilseeds",
        table_name="State-wise Production of Non-Foodgrains - Oilseeds",
        publication_keywords="production",
        organization="Unified Portal for Agricultural Statistics",
    )
    wrong_cand = DiscoveredCandidate(
        id="wrong_yield",
        title="UPAg Area & Productivity - Total Oil Seeds (Yield, Total, 2026-27)",
        document_url="https://upag.gov.in/area-productivity",
        source_page_url="https://upag.gov.in/area-productivity",
        format="CSV",
        sha256="a" * 64,
        validation_status="VALID",
        discovery_method="ADAPTER_DASHBOARD_DATA_API",
        raw_metadata={"effective_filters": {"crop": "Total Oil Seeds", "metric": "Yield", "season": "Total", "year": "2026-27"}},
    )
    res = eng._process_and_finalize_candidates(
        canonical_url="https://upag.gov.in/area-productivity",
        site_title="upag.gov.in",
        organization="Unified Portal for Agricultural Statistics",
        url_type=eng._classify_url_type("https://upag.gov.in/area-productivity") if hasattr(eng, "_classify_url_type") else __import__("scrapers.universal_discovery", fromlist=["UrlType"]).UrlType.API_ENDPOINT,
        candidates=[wrong_cand],
    )
    assert res.status == "TARGET_PUBLICATION_NOT_FOUND"
    assert "Candidate rejected: metric mismatch." in (res.matching_explanation or "")
    assert "Core publication family keywords missing" not in (res.matching_explanation or "")

    # Area keyword rejects Production; Yield keyword rejects Area
    dims_area = PublicationKeywordResolver.resolve("Total Oilseeds", "area")
    ok, code, _ = validate_candidate_dimensions(
        {"title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)"},
        dims_area,
        "Total Oilseeds",
    )
    assert ok is False and code == "METRIC_MISMATCH"

    dims_yield = PublicationKeywordResolver.resolve("Total Oilseeds", "yield")
    ok, code, _ = validate_candidate_dimensions(
        {"title": "UPAg Area & Productivity - Total Oil Seeds (Area, Total, 2026-27)"},
        dims_yield,
        "Total Oilseeds",
    )
    assert ok is False and code == "METRIC_MISMATCH"


def test_10_12_wrong_crop_year_season_rejected():
    filters = UPAgFilterConfig(year="2026-27", crop="Total Oil Seeds", season="Total", metric="Production", explicit_year=True)
    with pytest.raises(ValueError, match="CROP_MISMATCH"):
        normalize_upag_dataset(_make_csv("Rice", "Production", "Total", "2026-27"), filters)
    with pytest.raises(ValueError, match="YEAR_MISMATCH"):
        normalize_upag_dataset(_make_csv("Total Oil Seeds", "Production", "Total", "2025-26"), filters)
    with pytest.raises(ValueError, match="SEASON_MISMATCH"):
        normalize_upag_dataset(_make_csv("Total Oil Seeds", "Production", "Kharif", "2026-27"), filters)


# 13-16: Organization preservation, no overwrite, and org/domain validation
def test_13_16_organization_preserved_and_invalid_org_domain_rejected():
    ok, code, _ = validate_source_organization_consistency("Ministry of Education", "https://upag.gov.in/area-productivity")
    assert ok is False and code == "SOURCE_CONFIGURATION_INVALID"

    ok2, _, _ = validate_source_organization_consistency("Unified Portal for Agricultural Statistics", "https://upag.gov.in/area-productivity")
    assert ok2 is True

    res_bad = OnboardingService().inspect_url(
        url="https://upag.gov.in/area-productivity",
        mode="monitor_specific",
        target_publication="Total Oilseeds",
        table_name="State-wise Production of Non-Foodgrains - Oilseeds",
        organization="Ministry of Education",
        publication_keywords="production",
    )
    assert res_bad.status == "FAILED"
    assert res_bad.final_classification == "SOURCE_CONFIGURATION_INVALID"

    with patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=_fake_dash_post):
        res_ok = OnboardingService().inspect_url(
            url="https://upag.gov.in/area-productivity",
            mode="monitor_specific",
            target_publication="Total Oilseeds",
            table_name="State-wise Production of Non-Foodgrains - Oilseeds",
            organization="Unified Portal for Agricultural Statistics",
            publication_keywords="production",
        )
        assert res_ok.status == "SUCCESS"
        assert res_ok.proposed_configuration["organization"] == "Unified Portal for Agricultural Statistics"
        assert res_ok.proposed_configuration["publication_keywords"] == "production"
        assert res_ok.proposed_configuration["table_name"] == "State-wise Production of Non-Foodgrains - Oilseeds"


# 17-21: Shared acquisition identity isolation & reuse across metrics and periods
def test_17_21_shared_acquisition_metric_and_period_isolation(tmp_path):
    svc = SharedAcquisitionService.get_instance()
    svc.clear_cycle_cache()

    id_area = svc.resolve_identity(
        organization="Unified Portal for Agricultural Statistics",
        url="https://upag.gov.in/area-productivity",
        target_publication="Total Oilseeds",
        reporting_period="2026-27",
        publication_keywords="area",
    )
    id_prod = svc.resolve_identity(
        organization="Unified Portal for Agricultural Statistics",
        url="https://upag.gov.in/area-productivity",
        target_publication="Total Oilseeds",
        reporting_period="2026-27",
        publication_keywords="production",
    )
    id_yield = svc.resolve_identity(
        organization="Unified Portal for Agricultural Statistics",
        url="https://upag.gov.in/area-productivity",
        target_publication="Total Oilseeds",
        reporting_period="2026-27",
        publication_keywords="yield",
    )
    id_prod_prev = svc.resolve_identity(
        organization="Unified Portal for Agricultural Statistics",
        url="https://upag.gov.in/area-productivity",
        target_publication="Total Oilseeds",
        reporting_period="2025-26",
        publication_keywords="production",
    )

    assert len({id_area.identity_key, id_prod.identity_key, id_yield.identity_key, id_prod_prev.identity_key}) == 4

    # Identical identities reuse one acquisition; revisions update shared acquisition
    db_path = tmp_path / "test_shared_kw.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionLocal() as db:
        src = Source(
            source_name="UPAg",
            organization="Unified Portal for Agricultural Statistics",
            source_url="https://upag.gov.in/area-productivity",
            publication_name="UPAg",
            frequency="DAILY",
        )
        db.add(src)
        db.flush()
        t1 = HBSTable(
            table_number="063",
            table_name="State-wise Production of Non-Foodgrains - Oilseeds",
            organization="Unified Portal for Agricultural Statistics",
            website_url="https://upag.gov.in/area-productivity",
            monitoring_endpoint_url="https://upag.gov.in/area-productivity",
            publication_title="Total Oilseeds",
            publication_name="Total Oilseeds",
            publication_target="Total Oilseeds",
            publication_keywords="production",
            frequency="DAILY",
            source_id=src.id,
        )
        t2 = HBSTable(
            table_number="963",
            table_name="State-wise Production of Non-Foodgrains - Oilseeds",
            organization="Unified Portal for Agricultural Statistics",
            website_url="https://upag.gov.in/area-productivity",
            monitoring_endpoint_url="https://upag.gov.in/area-productivity",
            publication_title="Total Oilseeds",
            publication_name="Total Oilseeds",
            publication_target="Total Oilseeds",
            publication_keywords="production",
            frequency="DAILY",
            source_id=src.id,
        )
        db.add_all([t1, t2])
        db.commit()

        ms = MonitorService(db)
        with patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=_fake_dash_post) as mock_post, \
             patch("scrapers.http_client.ProductionHTTPClient.get", return_value=MagicMock(status_code=200, text="<html></html>", content=b"<html></html>", headers={"content-type": "text/html"})):
            ms.monitor_hbs_table(t1, source=src, force_check=True)
            calls_after_t1 = mock_post.call_count
            res2 = ms.monitor_hbs_table(t2, source=src, force_check=True)
            assert mock_post.call_count == calls_after_t1  # Reused cycle acquisition!
            assert res2.access_method_used == "SHARED_ACQUISITION_REUSE"


# 22-25: Browser fallback receives identical keyword metric, rejects Yield when keyword=production, validates before save
def test_22_25_browser_fallback_inherits_keyword_metric_and_validates_before_save(tmp_path):
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="test-063-kw",
        initial_url="https://upag.gov.in/area-productivity",
        target_publication="Total Oilseeds",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://upag.gov.in/area-productivity",
        table_name="State-wise Production of Non-Foodgrains - Oilseeds",
        organization="Unified Portal for Agricultural Statistics",
        publication_keywords="production",
        dashboard_parameters=json.dumps({"crop": "Total Oil Seeds", "metric": "Yield"}),  # default/stale Yield must NOT override keyword
    )
    mock_worker = MagicMock()
    prod_csv = _make_csv("Total Oil Seeds", "Production", "Total", "2026-27")
    mock_worker.submit.return_value = (prod_csv, "Area_Productivity_map.csv", None, None)

    with patch.object(mgr, "close_session"):
        res = mgr._try_upag_browser_acquisition(
            session=sess,
            worker=mock_worker,
            url="https://upag.gov.in/area-productivity",
            keep_session_open=False,
            keep_session_open_on_success=False,
        )
    assert res is not None and res["success"] is True
    assert res["effective_filters"]["metric"] == "Production"

    # Save must reject a Yield candidate when keyword is production
    db_path = tmp_path / "test_save_kw.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with SessionLocal() as db:
        ok, msg, _ = OnboardingService.save_onboarded_table(
            session=db,
            config={
                "table_number": "063",
                "table_name": "State-wise Production of Non-Foodgrains - Oilseeds",
                "organization": "Unified Portal for Agricultural Statistics",
                "source_url": "https://upag.gov.in/area-productivity",
                "publication_target": "Total Oilseeds",
                "publication_keywords": "production",
            },
            initial_snapshot={
                "title": "UPAg Area & Productivity - Total Oil Seeds (Yield, Total, 2026-27)",
                "document_url": "https://upag.gov.in/area-productivity",
                "format": "CSV",
                "sha256": "b" * 64,
                "validation_status": "VALID",
                "discovery_method": "ADAPTER_DASHBOARD_DATA_API",
            },
        )
        assert ok is False
        assert "metric mismatch" in msg.lower()
