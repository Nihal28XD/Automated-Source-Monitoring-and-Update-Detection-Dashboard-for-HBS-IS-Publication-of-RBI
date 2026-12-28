"""Comprehensive test suite for Generalized 'Copy Configuration to Other Tables' feature.

Covers all 30 verification scenarios:
1. Copy configuration from one table to one target.
2. Copy configuration from one table to multiple targets.
3. Copy only selected fields.
4. Copy all safe configuration.
5. Do not copy table number.
6. Do not copy table name.
7. Do not copy hashes.
8. Do not copy monitoring history.
9. Do not copy notification logs.
10. Do not copy scheduler state.
11. Preserve target table identity.
12. Preserve target table history.
13. Preserve target baseline hash.
14. Shared Source record is reused.
15. monitoring_endpoint_url remains table-level.
16. API parameters copied correctly.
17. Publication configuration copied correctly.
18. Existing target configuration warning shown in preview.
19. Skip target works.
20. Overwrite works.
21. Cancel / no-target selected works.
22. Atomic rollback works.
23. Copy operation survives database commit / reload.
24. Values remain after application restart / session re-query.
25. Editing target afterward does not affect source table.
26. Copying to multiple tables remains isolated.
27. No organization-specific hardcoding.
28. No duplicate Source records created.
29. No new HBSTable records created.
30. Audit information recorded in remarks.
"""

from datetime import datetime, timezone
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    APIStatus,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def setup_tables(db_session: Session):
    """Set up source and target tables with distinct configurations and histories."""
    # Shared Source
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="Sample Registration System",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        api_parameters="sk=SRSB&include_resources=true",
    )
    db_session.add(src)
    db_session.flush()

    # Source Table (Table 002) - fully configured
    tbl_002 = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB",
        access_method=AccessMethod.AUTO,
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        api_parameters="sk=SRSB&include_resources=true",
        publication_section="SRS Bulletin",
        publication_target="SRS Bulletin",
        publication_variant="Birth Rate Bulletin",
        publication_keywords="SRS, Birth Rate, Statement 1",
        publication_exclude_keywords="Death Rate, Infant Mortality",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
        expected_release_month=9,
        expected_release_day=15,
        active=True,
    )

    # Target Table 1 (Table 003) - with existing distinct configuration
    tbl_003 = HBSTable(
        table_number="003",
        table_name="State-wise Death Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://old-endpoint.gov.in/table003",
        access_method=AccessMethod.HTML,
        api_url=None,
        api_parameters=None,
        publication_section="Old Death Section",
        publication_target="Old Target",
        publication_variant=None,
        publication_keywords="Old Death Keywords",
        publication_exclude_keywords=None,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )

    # Target Table 2 (Table 004) - unconfigured
    tbl_004 = HBSTable(
        table_number="004",
        table_name="State-wise Infant Mortality Rate",
        source_id=src.id,
        monitoring_endpoint_url=None,
        access_method=AccessMethod.AUTO,
        api_url=None,
        api_parameters=None,
        publication_section=None,
        publication_target=None,
        publication_variant=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )

    # Target Table 3 (Table 005) - unconfigured
    tbl_005 = HBSTable(
        table_number="005",
        table_name="State-wise Total Fertility Rate",
        source_id=src.id,
        monitoring_endpoint_url=None,
        access_method=AccessMethod.AUTO,
        api_url=None,
        api_parameters=None,
        publication_section=None,
        publication_target=None,
        publication_variant=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )

    db_session.add_all([tbl_002, tbl_003, tbl_004, tbl_005])
    db_session.flush()

    # Historical runs and baselines for Table 002
    h_002 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_002.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Birth Rate Bulletin 2023",
        publication_period="2023",
        hash_value="2222222222222222222222222222222222222222222222222222222222222222",
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )

    # Historical runs and baseline for Table 003
    h_003 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_003.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Death Rate Bulletin 2022",
        publication_period="2022",
        hash_value="3333333333333333333333333333333333333333333333333333333333333333",
        detected_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
    )

    # Notification log for Table 003
    notif_003 = NotificationLog(
        source_id=src.id,
        hbs_table_id=tbl_003.id,
        notification_type="EMAIL",
        recipient="officer@rbi.org.in",
        subject="Table 003 Notification",
        sent_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        delivery_status=DeliveryStatus.SENT,
    )

    db_session.add_all([h_002, h_003, notif_003])
    db_session.commit()

    return {
        "source": src,
        "tbl_002": tbl_002,
        "tbl_003": tbl_003,
        "tbl_004": tbl_004,
        "tbl_005": tbl_005,
        "h_002": h_002,
        "h_003": h_003,
        "notif_003": notif_003,
    }


# ---------------------------------------------------------------------------
# Scenarios 1 & 2: Copy to One Target and Multiple Targets
# ---------------------------------------------------------------------------

def test_01_copy_configuration_to_single_target(db_session: Session, setup_tables):
    """1. Copy configuration from one table to one target."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    assert res["success"] is True
    assert res["updated_count"] == 1
    assert tgt_tbl.id in res["target_table_ids"]

    # Verify copied configuration on target table
    db_session.refresh(tgt_tbl)
    assert tgt_tbl.monitoring_endpoint_url == src_tbl.monitoring_endpoint_url
    assert tgt_tbl.access_method == src_tbl.access_method
    assert tgt_tbl.api_url == src_tbl.api_url
    assert tgt_tbl.api_parameters == src_tbl.api_parameters
    assert tgt_tbl.publication_target == src_tbl.publication_target


def test_02_copy_configuration_to_multiple_targets(db_session: Session, setup_tables):
    """2. Copy configuration from one table to multiple targets."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    targets = [data["tbl_003"], data["tbl_004"], data["tbl_005"]]
    target_ids = [t.id for t in targets]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=target_ids,
        overwrite_existing=True,
    )
    db_session.commit()

    assert res["success"] is True
    assert res["updated_count"] == 3
    assert set(res["target_table_ids"]) == set(target_ids)

    for t in targets:
        db_session.refresh(t)
        assert t.monitoring_endpoint_url == src_tbl.monitoring_endpoint_url
        assert t.publication_target == "SRS Bulletin"


# ---------------------------------------------------------------------------
# Scenarios 3 & 4: Copy Selected Fields vs All Safe Configuration
# ---------------------------------------------------------------------------

def test_03_copy_only_selected_fields(db_session: Session, setup_tables):
    """3. Copy only selected fields (e.g. only publication_target and publication_section)."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy=["publication_target", "publication_section"],
    )
    db_session.commit()

    db_session.refresh(tgt_tbl)
    assert tgt_tbl.publication_target == "SRS Bulletin"
    assert tgt_tbl.publication_section == "SRS Bulletin"
    # Unselected fields must remain unchanged
    assert tgt_tbl.monitoring_endpoint_url is None
    assert tgt_tbl.api_url is None


def test_04_copy_all_safe_configuration(db_session: Session, setup_tables):
    """4. Copy all safe configuration fields."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_005"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy="ALL",
    )
    db_session.commit()

    db_session.refresh(tgt_tbl)
    for field in DashboardService.SAFE_COPY_FIELD_KEYS:
        assert getattr(tgt_tbl, field) == getattr(src_tbl, field)


# ---------------------------------------------------------------------------
# Scenarios 5 - 13: Identity, History, Hash, and Scheduler Preservation
# ---------------------------------------------------------------------------

def test_05_do_not_copy_table_number(db_session: Session, setup_tables):
    """5. Do not copy table number."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.refresh(tgt_tbl)
    assert tgt_tbl.table_number == "003"


def test_06_do_not_copy_table_name(db_session: Session, setup_tables):
    """6. Do not copy table name."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.refresh(tgt_tbl)
    assert tgt_tbl.table_name == "State-wise Death Rate"


def test_07_do_not_copy_or_reset_hashes(db_session: Session, setup_tables):
    """7. Do not copy or overwrite target baseline SHA-256 hashes."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]
    h_003_orig = data["h_003"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.commit()

    # Target table's history hash must remain strictly unchanged
    latest_hist = db_session.scalar(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == tgt_tbl.id)
        .order_by(MonitoringHistory.detected_at.desc())
    )
    assert latest_hist is not None
    assert latest_hist.hash_value == "3333333333333333333333333333333333333333333333333333333333333333"


def test_08_do_not_copy_monitoring_history(db_session: Session, setup_tables):
    """8. Do not copy monitoring history between tables."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]  # Had 0 histories

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    hist_count_004 = db_session.scalar(
        select(func.count(MonitoringHistory.id)).where(MonitoringHistory.hbs_table_id == tgt_tbl.id)
    )
    assert hist_count_004 == 0


def test_09_do_not_copy_notification_logs(db_session: Session, setup_tables):
    """9. Do not copy notification logs between tables."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    notif_count = db_session.scalar(
        select(func.count(NotificationLog.id)).where(NotificationLog.hbs_table_id == tgt_tbl.id)
    )
    assert notif_count == 0


def test_10_do_not_copy_scheduler_state(db_session: Session, setup_tables):
    """10. Do not copy last_checked_at or retry_count."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    src_tbl.last_checked_at = datetime(2026, 8, 30, 10, 0, tzinfo=timezone.utc)
    src_tbl.retry_count = 3
    db_session.flush()

    tgt_tbl = data["tbl_004"]
    tgt_tbl.last_checked_at = None
    tgt_tbl.retry_count = 0
    db_session.flush()

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.refresh(tgt_tbl)
    assert tgt_tbl.last_checked_at is None
    assert tgt_tbl.retry_count == 0


def test_11_preserve_target_table_identity(db_session: Session, setup_tables):
    """11. Preserve target table identity (id, table_number, table_name)."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]
    orig_id = tgt_tbl.id

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.refresh(tgt_tbl)
    assert tgt_tbl.id == orig_id
    assert tgt_tbl.table_number == "003"
    assert tgt_tbl.table_name == "State-wise Death Rate"


def test_12_preserve_target_table_history(db_session: Session, setup_tables):
    """12. Target table retains its exact existing check logs."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]

    hist_before = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tgt_tbl.id)
    ).all()

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.commit()

    hist_after = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tgt_tbl.id)
    ).all()
    assert len(hist_after) == len(hist_before)
    assert hist_after[0].latest_publication_title == "SRS Death Rate Bulletin 2022"


def test_13_preserve_target_baseline_hash(db_session: Session, setup_tables):
    """13. Baseline hashes of source and target remain completely distinct."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_003"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        overwrite_existing=True,
    )
    db_session.commit()

    h_src = db_session.scalar(
        select(MonitoringHistory.hash_value).where(MonitoringHistory.hbs_table_id == src_tbl.id)
    )
    h_tgt = db_session.scalar(
        select(MonitoringHistory.hash_value).where(MonitoringHistory.hbs_table_id == tgt_tbl.id)
    )
    assert h_src == "2222222222222222222222222222222222222222222222222222222222222222"
    assert h_tgt == "3333333333333333333333333333333333333333333333333333333333333333"


# ---------------------------------------------------------------------------
# Scenarios 14 - 17: Source Sharing, Endpoint, API, and Publication Parameters
# ---------------------------------------------------------------------------

def test_14_shared_source_record_is_reused(db_session: Session, setup_tables):
    """14. Shared parent Source record is reused without creating duplicates."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]
    src_count_before = db_session.scalar(select(func.count(Source.id)))

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy=["source_id", "publication_target"],
    )
    db_session.commit()

    src_count_after = db_session.scalar(select(func.count(Source.id)))
    assert src_count_after == src_count_before
    assert tgt_tbl.source_id == src_tbl.source_id


def test_15_monitoring_endpoint_url_remains_table_level(db_session: Session, setup_tables):
    """15. monitoring_endpoint_url is an independent string copy on target."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy=["monitoring_endpoint_url"],
    )
    db_session.commit()

    # Modify target endpoint later
    tgt_tbl.monitoring_endpoint_url = "https://custom-target-endpoint.gov.in"
    db_session.flush()

    db_session.refresh(src_tbl)
    assert src_tbl.monitoring_endpoint_url == "https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB"


def test_16_api_parameters_copied_correctly(db_session: Session, setup_tables):
    """16. API parameters copied as exact structured string without flattening."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy=["api_parameters", "api_url"],
    )
    db_session.commit()

    db_session.refresh(tgt_tbl)
    assert tgt_tbl.api_parameters == "sk=SRSB&include_resources=true"


def test_17_publication_configuration_copied_correctly(db_session: Session, setup_tables):
    """17. Publication section, target, variant, keywords, and exclude keywords copied."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        fields_to_copy=[
            "publication_section",
            "publication_target",
            "publication_variant",
            "publication_keywords",
            "publication_exclude_keywords",
        ],
    )
    db_session.commit()

    db_session.refresh(tgt_tbl)
    assert tgt_tbl.publication_section == "SRS Bulletin"
    assert tgt_tbl.publication_target == "SRS Bulletin"
    assert tgt_tbl.publication_variant == "Birth Rate Bulletin"
    assert tgt_tbl.publication_keywords == "SRS, Birth Rate, Statement 1"
    assert tgt_tbl.publication_exclude_keywords == "Death Rate, Infant Mortality"


# ---------------------------------------------------------------------------
# Scenarios 18 - 22: Preview, Overwrite, Skip, Cancel, and Atomic Rollback
# ---------------------------------------------------------------------------

def test_18_existing_target_configuration_warning_in_preview(db_session: Session, setup_tables):
    """18. Preview correctly identifies targets with existing configuration and emits warnings."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_003 = data["tbl_003"]  # Has existing config
    tgt_004 = data["tbl_004"]  # Clean

    preview = DashboardService.preview_copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_003.id, tgt_004.id],
    )

    assert len(preview["targets"]) == 2
    assert len(preview["warnings"]) == 1
    assert preview["warnings"][0]["table_number"] == "003"
    assert preview["targets"][0]["has_existing_config"] is True
    assert preview["targets"][1]["has_existing_config"] is False


def test_19_skip_target_with_existing_config(db_session: Session, setup_tables):
    """19. When overwrite_existing=False, skip configured targets."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_003 = data["tbl_003"]  # Configured
    tgt_004 = data["tbl_004"]  # Unconfigured

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_003.id, tgt_004.id],
        overwrite_existing=False,
    )
    db_session.commit()

    assert res["updated_count"] == 1
    assert res["skipped_count"] == 1
    assert tgt_003.id in res["skipped_table_ids"]
    assert tgt_004.id in res["target_table_ids"]

    # Target 003 retained old configuration
    db_session.refresh(tgt_003)
    assert tgt_003.publication_target == "Old Target"

    # Target 004 received new configuration
    db_session.refresh(tgt_004)
    assert tgt_004.publication_target == "SRS Bulletin"


def test_20_overwrite_target_with_existing_config(db_session: Session, setup_tables):
    """20. When overwrite_existing=True, overwrite configured targets."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_003 = data["tbl_003"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_003.id],
        overwrite_existing=True,
    )
    db_session.commit()

    assert res["updated_count"] == 1
    db_session.refresh(tgt_003)
    assert tgt_003.publication_target == "SRS Bulletin"
    assert tgt_003.publication_section == "SRS Bulletin"


def test_21_cancel_or_no_targets_selected(db_session: Session, setup_tables):
    """21. When no valid target tables are selected, return safe result without error."""
    data = setup_tables
    src_tbl = data["tbl_002"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[],
    )
    assert res["success"] is False
    assert res["updated_count"] == 0


def test_22_atomic_rollback_on_failure(db_session: Session, setup_tables):
    """22. Entire copy operation rolls back if an invalid target ID is encountered."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_004 = data["tbl_004"]

    with pytest.raises(ValueError):
        DashboardService.copy_table_configuration(
            session=db_session,
            source_table_id=src_tbl.id,
            target_table_ids=[tgt_004.id, 999999],  # 999999 does not exist
        )

    db_session.rollback()
    db_session.refresh(tgt_004)
    # Target 004 must remain unconfigured (rollback succeeded)
    assert tgt_004.publication_target is None


# ---------------------------------------------------------------------------
# Scenarios 23 - 30: Persistence, Isolation, Auditing, and Zero Duplicate Rows
# ---------------------------------------------------------------------------

def test_23_copy_operation_survives_commit_and_reload(db_session: Session, setup_tables):
    """23. Changes persist across database commit and session reload."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    # Expire and reload from database
    db_session.expire_all()
    reloaded = db_session.scalar(select(HBSTable).where(HBSTable.id == tgt_tbl.id))
    assert reloaded.publication_target == "SRS Bulletin"
    assert reloaded.api_parameters == "sk=SRSB&include_resources=true"


def test_24_values_remain_after_session_re_query(db_session: Session, setup_tables):
    """24. Re-querying via DashboardService returns updated configuration."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_005"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    overview = DashboardService.get_all_tables_overview(db_session)
    row_005 = next(r for r in overview if r["table_id"] == tgt_tbl.id)
    assert row_005["publication_target"] == "SRS Bulletin"
    assert row_005["monitoring_endpoint_url"] == src_tbl.monitoring_endpoint_url


def test_25_editing_target_afterward_does_not_affect_source(db_session: Session, setup_tables):
    """25. Editing target table afterward does not modify source table."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
    )
    db_session.commit()

    # Officer edits target table variant
    tgt_tbl.publication_variant = "Hindi Edition"
    db_session.commit()

    db_session.refresh(src_tbl)
    assert src_tbl.publication_variant == "Birth Rate Bulletin"


def test_26_copying_to_multiple_tables_remains_isolated(db_session: Session, setup_tables):
    """26. Multiple targets remain isolated from each other after copying."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    t3 = data["tbl_003"]
    t4 = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[t3.id, t4.id],
        overwrite_existing=True,
    )
    db_session.commit()

    # Modify t3
    t3.publication_keywords = "Custom T3 Keywords"
    db_session.commit()

    db_session.refresh(t4)
    assert t4.publication_keywords == src_tbl.publication_keywords
    assert t4.publication_keywords != "Custom T3 Keywords"


def test_27_no_organization_specific_hardcoding(db_session: Session):
    """27. Feature operates generically across arbitrary organizations."""
    src = Source(
        source_name="Ministry of Statistics & PI",
        organization="MOSPI",
        source_url="https://mospi.gov.in/reports",
        publication_name="Annual Survey of Industries",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    t1 = HBSTable(table_number="901", table_name="ASI Summary", source=src, publication_target="ASI Report")
    t2 = HBSTable(table_number="902", table_name="ASI Factory Output", source=src)
    db_session.add_all([src, t1, t2])
    db_session.flush()

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=t1.id,
        target_table_ids=[t2.id],
    )
    assert res["success"] is True
    assert t2.publication_target == "ASI Report"


def test_28_no_duplicate_source_records(db_session: Session, setup_tables):
    """28. No duplicate Source rows are created."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    targets = [data["tbl_003"], data["tbl_004"], data["tbl_005"]]

    count_before = db_session.scalar(select(func.count(Source.id)))

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[t.id for t in targets],
        overwrite_existing=True,
    )
    db_session.commit()

    count_after = db_session.scalar(select(func.count(Source.id)))
    assert count_after == count_before


def test_29_no_new_hbs_table_records(db_session: Session, setup_tables):
    """29. No new HBSTable records are created."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    targets = [data["tbl_003"], data["tbl_004"]]

    tbl_count_before = db_session.scalar(select(func.count(HBSTable.id)))

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[t.id for t in targets],
        overwrite_existing=True,
    )
    db_session.commit()

    tbl_count_after = db_session.scalar(select(func.count(HBSTable.id)))
    assert tbl_count_after == tbl_count_before


def test_30_audit_information_recorded_in_remarks(db_session: Session, setup_tables):
    """30. Lightweight audit trail recorded in target table remarks."""
    data = setup_tables
    src_tbl = data["tbl_002"]
    tgt_tbl = data["tbl_004"]

    DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src_tbl.id,
        target_table_ids=[tgt_tbl.id],
        user_audit="Officer Sharma",
    )
    db_session.commit()

    db_session.refresh(tgt_tbl)
    assert tgt_tbl.remarks is not None
    assert "Configuration copied from Table 002" in tgt_tbl.remarks
    assert "Officer Sharma" in tgt_tbl.remarks
