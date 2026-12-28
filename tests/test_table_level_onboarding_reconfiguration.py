"""Tests for table-level Universal Onboarding and existing table reconfiguration."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.onboarding_service import OnboardingService


def test_reconfigure_existing_table_in_place(db_session: Session, sample_source: Source) -> None:
    """Verify that reconfiguring an existing table updates it in-place without generating duplicate PUB-XXXX-1 tables."""
    # 1. Create existing table
    table = HBSTable(
        table_number="HBS_TABLE_42",
        table_name="State Financial Overview",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://source.gov.in/old-page",
        publication_target="Old Target Report",
        access_method=AccessMethod.HTML,
        frequency=UpdateFrequency.MONTHLY,
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    # 2. Add an initial baseline snapshot
    old_snapshot = PublicationSnapshot(
        hbs_table_id=table.id,
        publication_label="State Financial Overview 2022",
        publication_period="2022-23",
        document_url="https://source.gov.in/doc2022.pdf",
        sha256="old_sha256_hash_1111111111111111111111111111111111111111111111111111",
        is_current=True,
    )
    db_session.add(old_snapshot)
    db_session.commit()

    # 3. Reconfigure via Universal Onboarding
    config_payload = {
        "table_id": table.id,
        "is_reconfiguration": True,
        "table_number": "HBS_TABLE_42",
        "table_name": "State Financial Overview Reconfigured",
        "organization": "State Finance Ministry",
        "source_url": "https://source.gov.in/portal",
        "monitoring_endpoint_url": "https://source.gov.in/budget-reports",
        "publication_target": "National Multidimensional Poverty Index",
        "publication_section": "Division of Sustainable Development",
        "access_method": "BROWSER",
        "frequency": "MONTHLY",
        "publication_type": "PDF",
    }
    initial_snapshot_candidate = {
        "title": "National Multidimensional Poverty Index 2024-25",
        "sha256": "new_sha256_hash_2222222222222222222222222222222222222222222222222222",
        "document_url": "https://source.gov.in/nmp_2024_25.pdf",
        "format": "PDF",
        "file_size": 2048500,
        "publication_period": "2024-25",
        "discovery_method": "BROWSER",
    }

    ok, msg, res = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config_payload,
        initial_snapshot=initial_snapshot_candidate,
    )

    assert ok is True, f"Reconfiguration failed: {msg}"
    assert res is not None
    assert res["table_number"] == "HBS_TABLE_42"

    # Verify no duplicate table was created
    all_tables = db_session.scalars(select(HBSTable)).all()
    assert len(all_tables) == 1
    reconfigured = all_tables[0]
    assert reconfigured.id == table.id
    assert reconfigured.table_number == "HBS_TABLE_42"
    assert reconfigured.table_name == "State Financial Overview Reconfigured"
    assert reconfigured.monitoring_endpoint_url == "https://source.gov.in/nmp_2024_25.pdf"
    assert reconfigured.publication_target == "National Multidimensional Poverty Index"
    assert reconfigured.access_method == AccessMethod.BROWSER

    # Verify history is preserved: older snapshot is marked is_current=False, new one is True
    snapshots = (
        db_session.scalars(
            select(PublicationSnapshot)
            .where(PublicationSnapshot.hbs_table_id == table.id)
            .order_by(PublicationSnapshot.id.asc())
        )
        .all()
    )
    assert len(snapshots) == 2
    assert snapshots[0].is_current is False
    assert snapshots[0].sha256 == "old_sha256_hash_1111111111111111111111111111111111111111111111111111"
    assert snapshots[1].is_current is True
    assert snapshots[1].sha256 == "new_sha256_hash_2222222222222222222222222222222222222222222222222222"
    assert snapshots[1].acquisition_method == "BROWSER"


def test_reconfigure_by_table_number_matching(db_session: Session, sample_source: Source) -> None:
    """Verify that reconfiguration works when matching table_number without explicit table_id."""
    table = HBSTable(
        table_number="MOSPI_TABLE_10",
        table_name="State Domestic Product",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://mospi.gov.in/sdp",
        active=True,
    )
    db_session.add(table)
    db_session.commit()

    config_payload = {
        "is_reconfiguration": True,
        "table_number": "MOSPI_TABLE_10",
        "table_name": "State Domestic Product - Updated Target",
        "source_url": "https://mospi.gov.in",
        "monitoring_endpoint_url": "https://mospi.gov.in/sdp-v2",
        "publication_target": "GSVA and NSVA by Economic Activity",
        "access_method": "Excel",
        "frequency": "MONTHLY",
        "publication_type": "Excel",
    }

    candidate = {
        "title": "GSVA and NSVA by Economic Activity 2023-24",
        "sha256": "gsva_nsva_hash_4444444444444444444444444444444444444444444444444444",
        "document_url": "https://mospi.gov.in/sdp-v2.xlsx",
        "format": "Excel",
        "file_size": 102400,
        "publication_period": "2023-24",
    }

    ok, msg, res = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config_payload,
        initial_snapshot=candidate,
    )

    assert ok is True, f"Reconfiguration failed: {msg}"
    assert res["table_number"] == "MOSPI_TABLE_10"

    all_tables = db_session.scalars(select(HBSTable)).all()
    assert len(all_tables) == 1
    assert all_tables[0].table_name == "State Domestic Product - Updated Target"
    assert all_tables[0].publication_target == "GSVA and NSVA by Economic Activity"


def test_standalone_onboarding_creates_new_table(db_session: Session) -> None:
    """Verify that standalone onboarding workflow continues to create brand new tables."""
    config_payload = {
        "table_name": "New Portal Discovered Publication",
        "organization": "NITI Aayog",
        "source_url": "https://niti.gov.in",
        "monitoring_endpoint_url": "https://niti.gov.in/sustainable-development-goal",
        "publication_target": "SDG India Index",
        "access_method": "AUTO",
        "frequency": "MONTHLY",
        "publication_type": "PDF",
    }
    candidate = {
        "title": "SDG India Index Baseline Report",
        "sha256": "baseline_sdg_hash_3333333333333333333333333333333333333333333333333333",
        "document_url": "https://niti.gov.in/sdg_index.pdf",
        "format": "PDF",
        "file_size": 1500000,
        "publication_period": "2023-24",
    }

    ok, msg, res = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config_payload,
        initial_snapshot=candidate,
    )

    assert ok is True
    assert res is not None
    created_number = res["table_number"]
    assert created_number.startswith("PUB-")

    table = db_session.scalar(select(HBSTable).where(HBSTable.table_number == created_number))
    assert table is not None
    assert table.publication_target == "SDG India Index"

    # Baseline snapshot created
    snapshot = db_session.scalar(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table.id))
    assert snapshot is not None
    assert snapshot.is_current is True
    assert snapshot.sha256 == "baseline_sdg_hash_3333333333333333333333333333333333333333333333333333"
