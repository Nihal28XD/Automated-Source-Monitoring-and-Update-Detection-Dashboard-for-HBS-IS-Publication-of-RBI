"""Tests for atomic table configuration copying via DashboardService.

Migrated from legacy Streamlit dialog lifecycle tests to preserve
backend configuration-copy coverage without Streamlit dependencies.
"""

import pytest
from sqlalchemy.orm import Session

from database.models import AccessMethod, HBSTable, PublicationType, Source, UpdateFrequency
from services.dashboard_service import DashboardService


@pytest.fixture
def sample_table_setup(db_session: Session):
    """Set up test tables in database."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General",
        source_url="https://censusindia.gov.in/test",
        publication_name="Sample Registration System",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        api_url="https://censusindia.gov.in/api",
    )
    db_session.add(src)
    db_session.flush()

    tbl_002 = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/test/srsb",
        access_method=AccessMethod.AUTO,
        api_url="https://censusindia.gov.in/api",
        publication_section="SRS Bulletin",
        publication_target="SRS Bulletin",
        publication_variant="Birth Rate",
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl_003 = HBSTable(
        table_number="003",
        table_name="State-wise Death Rate",
        source_id=src.id,
        active=True,
    )
    db_session.add_all([tbl_002, tbl_003])
    db_session.commit()

    return {"src": src, "tbl_002": tbl_002, "tbl_003": tbl_003}


def test_copy_configuration_atomic_apply(db_session: Session, sample_table_setup):
    """Verify applying configuration successfully copies approved fields without altering identity."""
    data = sample_table_setup
    src = data["tbl_002"]
    tgt = data["tbl_003"]

    res = DashboardService.copy_table_configuration(
        session=db_session,
        source_table_id=src.id,
        target_table_ids=[tgt.id],
        fields_to_copy=[
            "monitoring_endpoint_url",
            "publication_target",
            "publication_section",
            "publication_variant",
        ],
    )
    db_session.commit()

    assert res["success"] is True
    db_session.refresh(tgt)
    assert tgt.table_number == "003"
    assert tgt.table_name == "State-wise Death Rate"
    assert tgt.monitoring_endpoint_url == "https://censusindia.gov.in/test/srsb"
    assert tgt.publication_target == "SRS Bulletin"
    assert tgt.publication_section == "SRS Bulletin"
    assert tgt.publication_variant == "Birth Rate"
