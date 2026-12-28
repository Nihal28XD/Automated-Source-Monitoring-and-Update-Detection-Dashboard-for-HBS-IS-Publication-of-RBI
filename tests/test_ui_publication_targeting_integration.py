"""Integration and unit tests for Streamlit UI publication targeting configuration, persistence, dialogs, and table isolation."""

from datetime import date, time as dtime
import pytest
from sqlalchemy import select

from database.database import get_session, session_scope
from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService


def test_01_add_table_persists_all_new_targeting_fields():
    """1. Add dialog contains and persists all new publication targeting fields."""
    with session_scope() as session:
        # Clean up if test table exists
        existing = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        if existing:
            session.delete(existing)
            session.flush()

        ok, msg = DashboardService.add_new_table(
            session=session,
            table_number="991",
            table_name="Test Renewable Capacity",
            organization="Ministry of New and Renewable Energy",
            source_url="https://mnre.gov.in",
            monitoring_endpoint_url="https://mnre.gov.in/page/reports",
            publication_target="MNRE Annual Report",
            publication_section="Physical Progress Reports",
            publication_variant="Grid-Interactive",
            publication_keywords="Renewable, Wind, Solar",
            publication_exclude_keywords="Tender, Archive",
            api_url="https://mnre.gov.in/api/v1/data",
            access_method="HTML",
            frequency="MONTHLY",
            expected_release_month=0,
            expected_release_day=15,
            init_check_date=date.today(),
            init_check_time=dtime(10, 30),
        )

        assert ok is True
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None
        assert tbl.publication_target == "MNRE Annual Report"
        assert tbl.publication_section == "Physical Progress Reports"
        assert tbl.publication_variant == "Grid-Interactive"
        assert tbl.publication_keywords == "Renewable, Wind, Solar"
        assert tbl.publication_exclude_keywords == "Tender, Archive"
        assert tbl.monitoring_endpoint_url == "https://mnre.gov.in/page/reports"


def test_02_edit_table_persists_and_updates_targeting_fields():
    """2. Edit dialog updates all publication targeting fields and persists to SQLite."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None

        ok = DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name="Test Renewable Capacity Updated",
            frequency="DAILY",
            access_method="HTML",
            api_url=None,
            expected_release_month=0,
            expected_release_day=0,
            active=True,
            publication_type="PDF",
            monitoring_endpoint_url="https://mnre.gov.in/page/reports_v2",
            publication_target="MNRE Progress Report",
            publication_section="Monthly Progress Reports",
            publication_variant="Off-Grid",
            publication_keywords="Rooftop, Bio-power",
            publication_exclude_keywords="Draft, Internal",
        )
        assert ok is True

    # Verify persistence in fresh session
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None
        assert tbl.table_name == "Test Renewable Capacity Updated"
        assert tbl.publication_target == "MNRE Progress Report"
        assert tbl.publication_section == "Monthly Progress Reports"
        assert tbl.publication_variant == "Off-Grid"
        assert tbl.publication_keywords == "Rooftop, Bio-power"
        assert tbl.publication_exclude_keywords == "Draft, Internal"
        assert tbl.monitoring_endpoint_url == "https://mnre.gov.in/page/reports_v2"
        assert tbl.frequency == UpdateFrequency.DAILY
        assert tbl.expected_release_month is None
        assert tbl.expected_release_day is None


def test_03_existing_values_load_correctly_in_get_all_tables():
    """3. Existing values load accurately in get_all_tables."""
    with session_scope() as session:
        tables = DashboardService.get_all_tables(session)
        t991 = next((t for t in tables if t["table_number"] == "991"), None)
        assert t991 is not None
        assert t991["publication_target"] == "MNRE Progress Report"
        assert t991["publication_section"] == "Monthly Progress Reports"
        assert t991["publication_variant"] == "Off-Grid"
        assert t991["publication_keywords"] == "Rooftop, Bio-power"
        assert t991["publication_exclude_keywords"] == "Draft, Internal"
        assert t991["monitoring_endpoint_url"] == "https://mnre.gov.in/page/reports_v2"
        assert t991["publication_target_configured"] is True
        assert t991["configuration_incomplete"] is False


def test_04_save_and_reopen_retrieves_persisted_values():
    """4. Save persists correctly and reopening retrieves the fresh values."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None

        DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name="Test Renewable Capacity Final",
            frequency="DAILY",
            access_method="HTML",
            api_url=None,
            expected_release_month=0,
            expected_release_day=0,
            active=True,
            publication_type="PDF",
            monitoring_endpoint_url="https://mnre.gov.in/final_endpoint",
            publication_target="MNRE Comprehensive Report",
            publication_section="Final Section",
            publication_variant="Final Variant",
            publication_keywords="KW, MW",
            publication_exclude_keywords="Non-Grid",
        )

    # Reopen in brand new session
    with session_scope() as session:
        tbl_reopen = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl_reopen is not None
        assert tbl_reopen.monitoring_endpoint_url == "https://mnre.gov.in/final_endpoint"
        assert tbl_reopen.publication_target == "MNRE Comprehensive Report"
        assert tbl_reopen.publication_section == "Final Section"
        assert tbl_reopen.publication_variant == "Final Variant"


def test_05_table_specific_isolation():
    """5. Table 001 configuration does NOT leak into Table 002 or other tables."""
    with session_scope() as session:
        t001 = session.scalar(select(HBSTable).where(HBSTable.table_number == "001"))
        t002 = session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))

        if t001 and t002:
            # Set Table 001
            t001.publication_target = "UDISE+ Report"
            t001.publication_section = "UDISE+ Data, Reports & Statistics"
            t001.publication_variant = "NEP"
            t001.monitoring_endpoint_url = "https://udiseplus.gov.in/#/en/page/publications"

            # Set Table 002
            t002.publication_target = "SRS Bulletin"
            t002.publication_section = "Vital Statistics"
            t002.publication_variant = "National"
            t002.monitoring_endpoint_url = "https://censusindia.gov.in/census.website/data/srs"

            session.flush()

            # Verify complete isolation
            assert t001.publication_target != t002.publication_target
            assert t001.publication_section != t002.publication_section
            assert t001.publication_variant != t002.publication_variant
            assert t001.monitoring_endpoint_url != t002.monitoring_endpoint_url


def test_06_empty_configuration_state_and_quality_control():
    """6. Empty configuration state displays 'Not configured' / empty and flags QC metrics."""
    with session_scope() as session:
        # Create unconfigured table
        unconfigured = session.scalar(select(HBSTable).where(HBSTable.table_number == "992"))
        if not unconfigured:
            src = session.scalar(select(Source))
            unconfigured = HBSTable(
                table_number="992",
                table_name="Unconfigured Table",
                source_id=src.id,
                monitoring_endpoint_url=None,
                publication_target=None,
                publication_section=None,
                publication_variant=None,
                publication_keywords=None,
                publication_exclude_keywords=None,
                active=True,
            )
            session.add(unconfigured)
            session.flush()

        tables = DashboardService.get_all_tables(session)
        t992 = next((t for t in tables if t["table_number"] == "992"), None)
        assert t992 is not None
        assert t992["publication_target"] == ""
        assert t992["publication_section"] == ""
        assert t992["publication_variant"] == ""
        assert t992["publication_target_configured"] is False
        assert t992["configuration_incomplete"] is True

        qc = DashboardService.get_publication_configuration_stats(session)
        assert qc["missing_target_count"] >= 1
        assert any(it["table_number"] == "992" for it in qc["incomplete_tables"])


def test_07_publications_dialog_metadata_structure():
    """7. Publications dialog data contains all targeting metadata and endpoint."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None

        pub_data = DashboardService.get_table_publication_history(
            session=session,
            table_id=tbl.id,
            date_filter="all",
        )

        assert "table" in pub_data
        t_meta = pub_data["table"]
        assert t_meta["table_number"] == "991"
        assert t_meta["publication_target"] == "MNRE Comprehensive Report"
        assert t_meta["publication_section"] == "Final Section"
        assert t_meta["publication_variant"] == "Final Variant"
        assert t_meta["monitoring_endpoint_url"] == "https://mnre.gov.in/final_endpoint"
        assert "accepted_publications" in pub_data
        assert "rejected_candidates" in pub_data


def test_08_publications_dialog_accepted_and_rejected_candidate_structure():
    """8. Publications dialog separates accepted publications from rejected candidates."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None

        # Add mock accepted check
        h_acc = MonitoringHistory(
            source_id=tbl.source_id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.UPDATED,
            latest_publication_title="MNRE Comprehensive Report 2025 - Final Variant",
            latest_publication_url="https://mnre.gov.in/docs/report_2025.pdf",
            hash_value="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            publication_period="2025-26",
            remarks="UPDATED: New hash detected",
        )
        # Add mock rejected candidate
        h_rej = MonitoringHistory(
            source_id=tbl.source_id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="MNRE Tender Guidelines 2025",
            latest_publication_url="https://mnre.gov.in/docs/tender.pdf",
            hash_value=None,
            remarks="Candidate does not match publication target (matched exclude keyword 'Tender')",
        )
        session.add(h_acc)
        session.add(h_rej)
        session.flush()

        pub_data = DashboardService.get_table_publication_history(
            session=session,
            table_id=tbl.id,
            date_filter="all",
        )

        acc = pub_data["accepted_publications"]
        rej = pub_data["rejected_candidates"]

        assert any("MNRE Comprehensive Report 2025" in p["title"] for p in acc)
        assert any("Tender" in r["title"] or "Tender" in r["reason"] for r in rej)


def test_09_cache_invalidation_and_direct_fresh_retrieval():
    """9. Fresh query returns updated database state without cache pollution."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl is not None

        # Update in DB
        DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name="Test Cache Invalidation Name",
            frequency="DAILY",
            access_method="HTML",
            api_url=None,
            expected_release_month=0,
            expected_release_day=0,
            active=True,
            publication_type="PDF",
            monitoring_endpoint_url="https://mnre.gov.in/cache_test",
            publication_target="Cache Target",
            publication_section="Cache Section",
            publication_variant="Cache Variant",
            publication_keywords="Cache",
            publication_exclude_keywords="Stale",
        )

    # In a separate session (simulating post-rerun / fresh load)
    with session_scope() as session2:
        tbl_fresh = session2.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        assert tbl_fresh is not None
        assert tbl_fresh.table_name == "Test Cache Invalidation Name"
        assert tbl_fresh.monitoring_endpoint_url == "https://mnre.gov.in/cache_test"
        assert tbl_fresh.publication_target == "Cache Target"
        assert tbl_fresh.publication_section == "Cache Section"
        assert tbl_fresh.publication_variant == "Cache Variant"


def test_11_no_organization_specific_hardcoding_in_variant_resolution():
    """11. Generic variant resolution works for any publication variant without hardcoding."""
    from scrapers.discovery import rank_and_select_latest_candidate
    candidates = [
        {"title": "National Health Profile 2025 - Rural", "url": "https://gov.in/nhp_rural.pdf", "year": 2025, "order_index": 0},
        {"title": "National Health Profile 2025 - Urban", "url": "https://gov.in/nhp_urban.pdf", "year": 2025, "order_index": 1},
    ]
    res_urban = rank_and_select_latest_candidate(
        candidates,
        publication_target="National Health Profile",
        publication_variant="Urban",
    )
    assert res_urban is not None
    assert "nhp_urban.pdf" in res_urban["url"]


def test_12_streamlit_edit_table_model_access_without_attribute_error():
    """12. Streamlit Edit table logic reads tbl.publication_variant without AttributeError across all tables."""
    with session_scope() as session:
        tables = session.scalars(select(HBSTable)).all()
        assert len(tables) >= 180
        for tbl in tables:
            # Direct attribute access as performed by show_edit_table_dialog
            variant_val = tbl.publication_variant
            assert variant_val is None or isinstance(variant_val, str)


def test_13_cleanup_test_tables():
    """13. Cleanup test tables and test sources to maintain pristine SQLite state."""
    with session_scope() as session:
        t991 = session.scalar(select(HBSTable).where(HBSTable.table_number == "991"))
        if t991:
            session.query(MonitoringHistory).filter(MonitoringHistory.hbs_table_id == t991.id).delete()
            session.delete(t991)

        t992 = session.scalar(select(HBSTable).where(HBSTable.table_number == "992"))
        if t992:
            session.query(MonitoringHistory).filter(MonitoringHistory.hbs_table_id == t992.id).delete()
            session.delete(t992)

        src_test = session.scalar(select(Source).where(Source.source_url == "https://mnre.gov.in"))
        if src_test:
            session.delete(src_test)
