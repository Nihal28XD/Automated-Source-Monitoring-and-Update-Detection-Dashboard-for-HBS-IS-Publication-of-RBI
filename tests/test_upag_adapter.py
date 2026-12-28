"""Dedicated regression tests for the UPAg dynamic dashboard adapter and shared monitoring."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringStatus, Source, UpdateFrequency
from scrapers.adapters import (
    CensusDiscoveryAdapter,
    MOSPIDiscoveryAdapter,
    UDISEDiscoveryAdapter,
    UPAgDiscoveryAdapter,
    get_discovery_adapter,
)
from scrapers.adapters.upag_adapter import (
    UPAgFilterConfig,
    compute_upag_content_hash,
    normalize_upag_dataset,
)
from scrapers.auto_scraper import AutoScraper
from services.monitor_service import MonitorService
from services.shared_acquisition_service import SharedAcquisitionService


SAMPLE_CSV_RICE_V1 = (
    "cropname,statename,cropyear,seasonname,Yield (Kg/Ha),majorcrops,Source\n"
    "Rice,Himachal Pradesh,2026-27,Total,2076.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Punjab,2026-27,Total,3988.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Uttarakhand,2026-27,Total,2710.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Haryana,2026-27,Total,3811.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Rajasthan,2026-27,Total,2612.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Uttar Pradesh,2026-27,Total,3039.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,All India,2026-27,Total,2950.0,\"Barley, Cotton\",DA&FW\n"
).encode("utf-8")

# Same statistical values, but reordered rows, trailing .00, and different volatile majorcrops UI column
SAMPLE_CSV_RICE_V1_UI_REORDERED = (
    "cropname,statename,cropyear,seasonname,Yield (Kg/Ha),majorcrops,Source\n"
    "Rice,All India,2026-27,Total,2950.00,\"Different UI Text\",DA&FW\n"
    "Rice,Uttar Pradesh,2026-27,Total,3039.00,\"Other\",DA&FW\n"
    "Rice,Rajasthan,2026-27,Total,2612,\"Other\",DA&FW\n"
    "Rice,Haryana,2026-27,Total,3811.0,\"Other\",DA&FW\n"
    "Rice,Uttarakhand,2026-27,Total,2710.0,\"Other\",DA&FW\n"
    "Rice,Punjab,2026-27,Total,3988.0,\"Other\",DA&FW\n"
    "Rice,Himachal Pradesh,2026-27,Total,2076.0,\"Other\",DA&FW\n"
).encode("utf-8")

# Same year (2026-27), same filters, revised Yield value for Punjab (3988.0 -> 4012.5)
SAMPLE_CSV_RICE_V2_REVISED = (
    "cropname,statename,cropyear,seasonname,Yield (Kg/Ha),majorcrops,Source\n"
    "Rice,Himachal Pradesh,2026-27,Total,2076.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Punjab,2026-27,Total,4012.5,\"Barley, Cotton\",DA&FW\n"
    "Rice,Uttarakhand,2026-27,Total,2710.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Haryana,2026-27,Total,3811.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Rajasthan,2026-27,Total,2612.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,Uttar Pradesh,2026-27,Total,3039.0,\"Barley, Cotton\",DA&FW\n"
    "Rice,All India,2026-27,Total,2955.0,\"Barley, Cotton\",DA&FW\n"
).encode("utf-8")


def _make_source_and_table(
    table_number: str = "080",
    table_name: str = "State-wise Estimates of Yield - Rice",
    publication_target: str = "Rice",
    dashboard_parameters: str | None = None,
    url: str = "https://upag.gov.in/area-productivity",
):
    src = Source(
        id=24,
        source_name="UPAg Portal",
        source_url=url,
        organization="Department of Agriculture & Farmers Welfare",
        publication_name="Area & Productivity",
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        id=int(table_number),
        table_number=table_number,
        table_name=table_name,
        organization="Department of Agriculture & Farmers Welfare",
        website_url=url,
        monitoring_endpoint_url=url,
        publication_target=publication_target,
        dashboard_parameters=dashboard_parameters,
        frequency=UpdateFrequency.DAILY,
        source_id=24,
    )
    return src, tbl


# 1. JS-rendered dashboard detection
def test_01_upag_can_handle_routes():
    assert UPAgDiscoveryAdapter.can_handle("https://upag.gov.in/area-productivity")
    assert UPAgDiscoveryAdapter.can_handle("https://www.upag.gov.in/area-productivity")
    assert UPAgDiscoveryAdapter.can_handle("https://dash.upag.gov.in/areaproductivitydash?hide=true")
    assert not UPAgDiscoveryAdapter.can_handle("https://www.mospi.gov.in/publications-reports")


# 2. Iframe / dashboard service detection when Method 2 fails -> Method 3 Playwright
def test_02_iframe_detection_and_missing_iframe_structure_change():
    src, tbl = _make_source_and_table()
    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl)
    with patch.object(adapter, "_try_method_1_official_api", return_value=None), \
         patch.object(adapter, "_try_method_2_dash_callback", return_value=None), \
         patch("playwright.sync_api.sync_playwright") as mock_pw:
        mock_browser = MagicMock()
        mock_ctx = MagicMock()
        mock_page = MagicMock()
        mock_page.frames = [MagicMock(url="https://upag.gov.in/area-productivity")]
        mock_ctx.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_ctx
        mock_pw.return_value.__enter__.return_value.chromium.launch.return_value = mock_browser

        res = adapter.discover()
        assert not res.success
        assert res.status == "SOURCE_STRUCTURE_CHANGED"
        # Verify SSL verification is never disabled (test 20)
        _, ctx_kwargs = mock_browser.new_context.call_args
        assert ctx_kwargs.get("ignore_https_errors") is False


# 3. Actual filter extraction
def test_03_filter_extraction_and_aliases():
    src, tbl = _make_source_and_table(
        table_number="069",
        table_name="State-wise Area of Foodgrains - Coarse Cereals",
        publication_target="Coarse Cereals",
        dashboard_parameters=json.dumps({"year": "2025-26", "season": "Kharif", "uom": "Thousand (Ha/Tonnes)"}),
    )
    filters = UPAgDiscoveryAdapter(src, hbs_table=tbl).resolve_filters()
    assert filters.crop == "Nutri/Coarse Cereals"
    assert filters.metric == "Area"
    assert filters.year == "2025-26"
    assert filters.explicit_year is True
    assert filters.season == "Kharif"
    assert filters.uom == "Thousand (Ha/Tonnes)"


# 4. Actual data response acquisition (Method 2 Dash callback)
def test_04_method2_dash_callback_acquisition():
    src, tbl = _make_source_and_table()
    mock_http = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "multi": True,
        "response": {
            "area-proc-dash-tab2-map-download": {
                "data": {
                    "content": SAMPLE_CSV_RICE_V1.decode("utf-8"),
                    "filename": "Area_Productivity_map.csv",
                }
            }
        },
    }
    mock_http.post.return_value = mock_resp

    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl, http_client=mock_http)
    res = adapter.discover()
    assert res.success is True
    assert res.discovery_method == "DASHBOARD_DATA_API"
    assert res.selected_candidate["record_count"] == 7
    assert res.selected_candidate["unique_states_count"] == 6
    assert len(res.selected_candidate["content_hash"]) == 64


# 5 & 19 & 20. Download Data browser event handling, temp file cleanup, SSL enabled
def test_05_19_20_playwright_download_cleanup_and_ssl(tmp_path):
    src, tbl = _make_source_and_table()
    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl)
    dl_file = tmp_path / "Area_Productivity_map.csv"
    dl_file.write_bytes(SAMPLE_CSV_RICE_V1)

    with patch.object(adapter, "_try_method_1_official_api", return_value=None), \
         patch.object(adapter, "_try_method_2_dash_callback", return_value=None), \
         patch("playwright.sync_api.sync_playwright") as mock_pw:
        mock_browser = MagicMock()
        mock_ctx = MagicMock()
        mock_page = MagicMock()
        mock_frame = MagicMock()
        mock_frame.url = "https://dash.upag.gov.in/areaproductivitydash?hide=true"
        mock_btn = MagicMock()
        mock_btn.count.return_value = 1
        mock_frame.locator.return_value = mock_btn
        mock_page.frames = [mock_frame]

        mock_dl = MagicMock()
        mock_dl.path.return_value = str(dl_file)
        mock_dl.suggested_filename = "Area_Productivity_map.csv"
        mock_page.expect_download.return_value.__enter__.return_value.value = mock_dl

        mock_ctx.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_ctx
        mock_pw.return_value.__enter__.return_value.chromium.launch.return_value = mock_browser

        res = adapter.discover()
        assert res.success is True
        assert res.discovery_method == "DASHBOARD_DOWNLOAD_CONTROL"
        assert res.raw_content == SAMPLE_CSV_RICE_V1
        # Temp file must be deleted in finally block (no permanent storage)
        assert not dl_file.exists()
        _, ctx_kwargs = mock_browser.new_context.call_args
        assert ctx_kwargs.get("ignore_https_errors") is False


# 6. Complete state-wise dataset extraction (not just Top 5)
def test_06_complete_statewise_dataset():
    f = UPAgFilterConfig(year="2026-27", crop="Rice", season="Total", metric="Yield")
    records, meta = normalize_upag_dataset(SAMPLE_CSV_RICE_V1, f)
    assert meta["record_count"] == 7
    assert meta["unique_states_count"] == 6
    assert meta["has_all_india"] is True


# 7. Invalid HTML response rejected
def test_07_invalid_html_rejected():
    f = UPAgFilterConfig()
    with pytest.raises(ValueError, match="INVALID_HTML_RESPONSE"):
        normalize_upag_dataset(b"<!DOCTYPE html><html><body>Login</body></html>", f)


# 8. Empty or incomplete dataset rejected
def test_08_empty_or_incomplete_rejected():
    f = UPAgFilterConfig()
    with pytest.raises(ValueError, match="EMPTY_DATASET"):
        normalize_upag_dataset(b"", f)
    incomplete_csv = (
        "cropname,statename,cropyear,seasonname,Yield (Kg/Ha)\n"
        "Rice,Punjab,2026-27,Total,3988.0\n"
        "Rice,Haryana,2026-27,Total,3811.0\n"
    ).encode("utf-8")
    with pytest.raises(ValueError, match="INCOMPLETE_DATASET"):
        normalize_upag_dataset(incomplete_csv, f)


# 9 & 10. Same year changed data -> new hash; same data changed UI -> same hash
def test_09_10_canonical_content_hash_sensitivity():
    f = UPAgFilterConfig(year="2026-27", crop="Rice", season="Total", metric="Yield")
    rec1, _ = normalize_upag_dataset(SAMPLE_CSV_RICE_V1, f)
    rec1_ui, _ = normalize_upag_dataset(SAMPLE_CSV_RICE_V1_UI_REORDERED, f)
    rec2, _ = normalize_upag_dataset(SAMPLE_CSV_RICE_V2_REVISED, f)

    h1 = compute_upag_content_hash(rec1, f)
    h1_ui = compute_upag_content_hash(rec1_ui, f)
    h2 = compute_upag_content_hash(rec2, f)

    assert h1 == h1_ui
    assert h1 != h2


# 11, 12, 13, 14. Shared acquisition identity isolation & reuse
def test_11_12_13_14_shared_identity_isolation():
    svc = SharedAcquisitionService.get_instance()
    id_rice_yield_1 = svc.resolve_identity(
        "DA&FW", "https://upag.gov.in/area-productivity", "Rice",
        table_name="State-wise Estimates of Yield - Rice",
    )
    id_rice_yield_2 = svc.resolve_identity(
        "DA&FW", "https://upag.gov.in/area-productivity", "Rice",
        table_name="Duplicate Yield - Rice",
    )
    id_wheat_yield = svc.resolve_identity(
        "DA&FW", "https://upag.gov.in/area-productivity", "Wheat",
        table_name="State-wise Estimates of Yield - Wheat",
    )
    id_rice_prod = svc.resolve_identity(
        "DA&FW", "https://upag.gov.in/area-productivity", "Rice",
        table_name="State-wise Production of Foodgrains - Rice",
    )
    id_rice_yield_2025 = svc.resolve_identity(
        "DA&FW", "https://upag.gov.in/area-productivity", "Rice",
        reporting_period="2025-26",
        table_name="State-wise Estimates of Yield - Rice",
    )

    assert id_rice_yield_1.identity_key == id_rice_yield_2.identity_key
    assert id_rice_yield_1.identity_key != id_wheat_yield.identity_key
    assert id_rice_yield_1.identity_key != id_rice_prod.identity_key
    assert id_rice_yield_1.identity_key != id_rice_yield_2025.identity_key


# 15, 16, 17, 18, 21. Monitoring lifecycle, concurrency, failure preservation, persistence
def test_15_16_17_18_21_monitoring_lifecycle_and_persistence(tmp_path):
    db_path = tmp_path / "test_upag.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    svc = SharedAcquisitionService.get_instance()
    svc.clear_cycle_cache()

    with SessionLocal() as db:
        src, tbl = _make_source_and_table()
        db.add(src)
        db.add(tbl)
        db.commit()

        # Check 1: Initial baseline
        ms = MonitorService(db)
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "response": {"area-proc-dash-tab2-map-download": {"data": {"content": SAMPLE_CSV_RICE_V1.decode("utf-8"), "filename": "Area_Productivity_map.csv"}}}
        }

        with patch("scrapers.http_client.ProductionHTTPClient.post", return_value=mock_resp), \
             patch("scrapers.http_client.ProductionHTTPClient.get", return_value=MagicMock(status_code=200, text="<html></html>", content=b"<html></html>", headers={"content-type": "text/html"})):
            res1 = ms.monitor_hbs_table(tbl, source=src, force_check=True)

        assert res1.comparison_result.status in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.UPDATED)
        db.refresh(tbl)
        first_hash = tbl.current_hash
        first_content_hash = tbl.current_content_hash
        first_change_at = tbl.last_data_change_at
        assert first_hash and len(first_hash) == 64
        assert first_content_hash and len(first_content_hash) == 64
        assert tbl.last_checked_at is not None

        # Check 2: Unchanged data (different UI metadata) -> NO_NEW_DATA, last_data_change_at preserved
        svc.clear_cycle_cache()
        mock_resp.json.return_value = {
            "response": {"area-proc-dash-tab2-map-download": {"data": {"content": SAMPLE_CSV_RICE_V1_UI_REORDERED.decode("utf-8"), "filename": "Area_Productivity_map.csv"}}}
        }
        with patch("scrapers.http_client.ProductionHTTPClient.post", return_value=mock_resp), \
             patch("scrapers.http_client.ProductionHTTPClient.get", return_value=MagicMock(status_code=200, text="<html></html>", content=b"<html></html>", headers={"content-type": "text/html"})):
            res2 = ms.monitor_hbs_table(tbl, source=src, force_check=True)
        assert res2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        db.refresh(tbl)
        assert tbl.current_content_hash == first_content_hash
        assert tbl.last_data_change_at == first_change_at

        # Check 3: Same-year revision -> UPDATED, new content hash, updated last_data_change_at
        svc.clear_cycle_cache()
        mock_resp.json.return_value = {
            "response": {"area-proc-dash-tab2-map-download": {"data": {"content": SAMPLE_CSV_RICE_V2_REVISED.decode("utf-8"), "filename": "Area_Productivity_map.csv"}}}
        }
        with patch("scrapers.http_client.ProductionHTTPClient.post", return_value=mock_resp), \
             patch("scrapers.http_client.ProductionHTTPClient.get", return_value=MagicMock(status_code=200, text="<html></html>", content=b"<html></html>", headers={"content-type": "text/html"})):
            res3 = ms.monitor_hbs_table(tbl, source=src, force_check=True)
        assert res3.comparison_result.status == MonitoringStatus.UPDATED
        db.refresh(tbl)
        assert tbl.current_content_hash != first_content_hash
        revised_content_hash = tbl.current_content_hash
        revised_raw_hash = tbl.current_hash

        # Check 4: Failure preserves previous hashes
        svc.clear_cycle_cache()
        with patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=RuntimeError("Network down")), \
             patch("scrapers.http_client.ProductionHTTPClient.get", return_value=MagicMock(status_code=200, text="<html></html>", content=b"<html></html>", headers={"content-type": "text/html"})), \
             patch.object(UPAgDiscoveryAdapter, "_try_method_3_playwright_download", return_value=None), \
             patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=b""), \
             patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", side_effect=RuntimeError("mocked browser")):
            ms.monitor_hbs_table(tbl, source=src, force_check=True)
        db.refresh(tbl)
        assert tbl.current_content_hash == revised_content_hash
        assert tbl.current_hash == revised_raw_hash

    # Simulate backend restart: new session sees persisted hashes & dashboard_parameters
    with SessionLocal() as db2:
        persisted = db2.query(HBSTable).filter(HBSTable.table_number == "080").one()
        assert persisted.current_content_hash == revised_content_hash
        assert persisted.current_hash == revised_raw_hash
        assert persisted.dashboard_parameters and "Rice" in persisted.dashboard_parameters


# 22. Existing non-UPAg adapters unaffected
def test_22_non_upag_adapters_unaffected():
    assert isinstance(get_discovery_adapter(Source(source_url="https://www.mospi.gov.in")), MOSPIDiscoveryAdapter)
    assert isinstance(get_discovery_adapter(Source(source_url="https://censusindia.gov.in")), CensusDiscoveryAdapter)
    assert isinstance(get_discovery_adapter(Source(source_url="https://udiseplus.gov.in")), UDISEDiscoveryAdapter)


# 23. Table 063 Total Oil Seeds crop mapping, wrong-crop rejection, and API->browser fallback
def test_23_table_063_oilseeds_mapping_mismatch_rejection_and_fallback(tmp_path):
    src, tbl_063 = _make_source_and_table(
        table_number="063",
        table_name="State-wise Production of Non-Foodgrains - Oilseeds",
        publication_target="Total Oilseeds",
    )
    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl_063)
    filters = adapter.resolve_filters()
    assert filters.crop == "Total Oil Seeds"
    assert filters.metric == "Production"
    assert filters.season == "Total"

    # Wrong crop response (e.g. Rice instead of Total Oil Seeds) must be rejected
    with pytest.raises(ValueError, match="CROP_MISMATCH"):
        normalize_upag_dataset(SAMPLE_CSV_RICE_V1, filters)

    # API failure -> Playwright fallback using same filters
    oilseeds_csv = (
        "cropname,statename,cropyear,seasonname,Production (Lakh Tonnes),majorcrops,Source\n"
        "Total Oil Seeds,Rajasthan,2026-27,Total,85.2,\"\",DA&FW\n"
        "Total Oil Seeds,Madhya Pradesh,2026-27,Total,72.4,\"\",DA&FW\n"
        "Total Oil Seeds,Gujarat,2026-27,Total,61.1,\"\",DA&FW\n"
        "Total Oil Seeds,Maharashtra,2026-27,Total,54.0,\"\",DA&FW\n"
        "Total Oil Seeds,Uttar Pradesh,2026-27,Total,18.3,\"\",DA&FW\n"
        "Total Oil Seeds,All India,2026-27,Total,380.5,\"\",DA&FW\n"
    ).encode("utf-8")
    dl_file = tmp_path / "Area_Productivity_map.csv"
    dl_file.write_bytes(oilseeds_csv)

    with patch.object(adapter, "_try_method_1_official_api", return_value=None), \
         patch.object(adapter, "_try_method_2_dash_callback", return_value=None), \
         patch("playwright.sync_api.sync_playwright") as mock_pw:
        mock_browser = MagicMock()
        mock_ctx = MagicMock()
        mock_page = MagicMock()
        mock_frame = MagicMock()
        mock_frame.url = "https://dash.upag.gov.in/areaproductivitydash?hide=true"
        mock_btn = MagicMock()
        mock_btn.count.return_value = 1
        mock_btn.input_value.return_value = ""
        mock_frame.locator.return_value = mock_btn
        mock_page.frames = [mock_frame]

        mock_dl = MagicMock()
        mock_dl.path.return_value = str(dl_file)
        mock_dl.suggested_filename = "Area_Productivity_map.csv"
        mock_page.expect_download.return_value.__enter__.return_value.value = mock_dl

        mock_ctx.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_ctx
        mock_pw.return_value.__enter__.return_value.chromium.launch.return_value = mock_browser

        res = adapter.discover()
        assert res.success is True
        assert res.discovery_method == "DASHBOARD_DOWNLOAD_CONTROL"
        assert res.selected_candidate["effective_filters"]["crop"] == "Total Oil Seeds"
        assert res.selected_candidate["effective_filters"]["metric"] == "Production"
        assert not dl_file.exists()


# 24. Tables 064 (Cotton(Lint) -> Cotton), 066 (Raw Jute & Mesta -> Jute & Mesta), and UniversalDiscoveryEngine bypass of generic title rejection
def test_24_tables_064_066_crop_mapping_and_universal_discovery():
    from scrapers.universal_discovery import UniversalDiscoveryEngine

    cotton_csv = (
        "cropname,statename,cropyear,seasonname,Production (Lakh Tonnes),majorcrops,Source\n"
        "Cotton,Gujarat,2026-27,Total,85.2,\"\",DA&FW\n"
        "Cotton,Maharashtra,2026-27,Total,72.4,\"\",DA&FW\n"
        "Cotton,Telangana,2026-27,Total,45.1,\"\",DA&FW\n"
        "Cotton,Rajasthan,2026-27,Total,24.0,\"\",DA&FW\n"
        "Cotton,Haryana,2026-27,Total,18.3,\"\",DA&FW\n"
        "Cotton,All India,2026-27,Total,310.5,\"\",DA&FW\n"
    ).encode("utf-8")

    jute_mesta_csv = (
        "cropname,statename,cropyear,seasonname,Production (Lakh Tonnes),majorcrops,Source\n"
        "Jute & Mesta,West Bengal,2026-27,Total,75.2,\"\",DA&FW\n"
        "Jute & Mesta,Assam,2026-27,Total,8.4,\"\",DA&FW\n"
        "Jute & Mesta,Bihar,2026-27,Total,9.1,\"\",DA&FW\n"
        "Jute & Mesta,Odisha,2026-27,Total,1.0,\"\",DA&FW\n"
        "Jute & Mesta,Andhra Pradesh,2026-27,Total,0.8,\"\",DA&FW\n"
        "Jute & Mesta,All India,2026-27,Total,96.5,\"\",DA&FW\n"
    ).encode("utf-8")

    def fake_post(url, json=None, headers=None, timeout=25):
        crop = (json or {}).get("state", [{}])[6].get("value")
        csv_bytes = cotton_csv if crop == "Cotton" else jute_mesta_csv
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

    with patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=fake_post):
        eng_064 = UniversalDiscoveryEngine(
            url="https://upag.gov.in/area-productivity",
            mode="monitor_specific",
            target_publication="Cotton(Lint)",
            table_name="State-wise Production of Non-Foodgrains - Cotton (Lint)",
        )
        res_064 = eng_064.inspect()
        assert res_064.status == "SUCCESS"
        assert res_064.acquisition_method == "API"
        assert res_064.selected_candidate is not None
        assert "Cotton" in res_064.selected_candidate.title

        eng_066 = UniversalDiscoveryEngine(
            url="https://upag.gov.in/area-productivity",
            mode="monitor_specific",
            target_publication="Raw Jute & Mesta",
            table_name="State-wise Production of Non-Foodgrains - Raw Jute & Mesta",
        )
        res_066 = eng_066.inspect()
        assert res_066.status == "SUCCESS"
        assert res_066.acquisition_method == "API"
        assert res_066.selected_candidate is not None
        assert "Jute & Mesta" in res_066.selected_candidate.title
        assert res_064.selected_candidate.sha256 != res_066.selected_candidate.sha256


# 25. Table 072 unsupported horticulture dataset rejected cleanly without substitution
def test_25_table_072_unsupported_horticulture_rejected():
    src, tbl_072 = _make_source_and_table(
        table_number="072",
        table_name="State-wise Area of Total Fruits",
        publication_target="Area and Production of Horticulture crops",
    )
    adapter = UPAgDiscoveryAdapter(src, hbs_table=tbl_072)
    res = adapter.discover()
    assert res.success is False
    assert res.status == "UNSUPPORTED_FILTER_COMBINATION"
    assert "UNSUPPORTED_DATASET" in (res.remarks or "")


# 26. InteractiveBrowserManager UPAg acquisition uses identical filters and does not stay WAITING_FOR_USER
def test_26_interactive_browser_upag_auto_acquisition_no_waiting_for_user():
    from services.interactive_browser_service import InteractiveBrowserManager, InteractiveBrowserSession, InteractiveSessionState

    jute_csv = (
        "cropname,statename,cropyear,seasonname,Production (Lakh Tonnes),majorcrops,Source\n"
        "Jute & Mesta,West Bengal,2026-27,Total,75.2,\"\",DA&FW\n"
        "Jute & Mesta,Assam,2026-27,Total,8.4,\"\",DA&FW\n"
        "Jute & Mesta,Bihar,2026-27,Total,9.1,\"\",DA&FW\n"
        "Jute & Mesta,Odisha,2026-27,Total,1.0,\"\",DA&FW\n"
        "Jute & Mesta,Andhra Pradesh,2026-27,Total,0.8,\"\",DA&FW\n"
        "Jute & Mesta,All India,2026-27,Total,96.5,\"\",DA&FW\n"
    ).encode("utf-8")

    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="test-upag-sess",
        initial_url="https://upag.gov.in/area-productivity",
        target_publication="Raw Jute & Mesta",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://upag.gov.in/area-productivity",
        table_name="State-wise Production of Non-Foodgrains - Raw Jute & Mesta",
        organization="Unified portal for agricultural statistics",
    )
    mock_worker = MagicMock()
    mock_worker.submit.return_value = (jute_csv, "Area_Productivity_map.csv", None, None)

    with patch.object(mgr, "close_session"):
        res = mgr._try_upag_browser_acquisition(
            session=sess,
            worker=mock_worker,
            url="https://upag.gov.in/area-productivity",
            keep_session_open=False,
            keep_session_open_on_success=False,
        )
    assert res is not None
    assert res["success"] is True
    assert res["session_status"] == InteractiveSessionState.COMPLETED.value
    assert res["effective_filters"]["crop"] == "Jute & Mesta"
    assert res["effective_filters"]["metric"] == "Production"
    assert res["content_hash"]
    assert res["raw_content"] == jute_csv


# 27. Shared acquisition identity uses table_name and dashboard_parameters to prevent cross-crop collisions
def test_27_shared_identity_uses_table_name_and_dashboard_params():
    from services.shared_acquisition_service import SharedAcquisitionService

    svc = SharedAcquisitionService.get_instance()
    _, t064 = _make_source_and_table("064", "State-wise Production of Non-Foodgrains - Cotton (Lint)", "Cotton(Lint)")
    _, t066 = _make_source_and_table("066", "State-wise Production of Non-Foodgrains - Raw Jute & Mesta", "Raw Jute & Mesta")
    _, t066_dup = _make_source_and_table("966", "State-wise Production of Non-Foodgrains - Raw Jute & Mesta", "Raw Jute & Mesta")
    t064.id, t066.id, t066_dup.id = 64, 66, 966

    assert svc.are_tables_in_same_group(t064, t066) is False
    assert svc.are_tables_in_same_group(t066, t066_dup) is True
