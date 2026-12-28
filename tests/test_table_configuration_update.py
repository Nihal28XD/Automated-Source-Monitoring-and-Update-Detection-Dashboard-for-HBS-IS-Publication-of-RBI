"""Regression tests for table configuration updates, title deduplication, rollback, and schema compatibility."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Text, create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.app import app, get_db
from database.database import _migrate_postgres_schema, _migrate_sqlite_schema
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService


@pytest.fixture()
def sqlite_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    sess = SessionLocal()
    try:
        yield sess, engine
    finally:
        sess.close()
        engine.dispose()


def _seed_source_and_table(sess, pub_name="Original Source Publication", pub_title="Original Table Title"):
    src = Source(
        source_name="RBI",
        organization="RBI",
        source_url="https://data.rbi.org.in/DBIE/#/dbie/reports/test",
        publication_name=pub_name,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    sess.add(src)
    sess.flush()
    tbl = HBSTable(
        table_number="158",
        table_name="State-wise Credit to Industry by Scheduled Commercial Banks",
        organization="RBI",
        website_url=src.source_url,
        monitoring_endpoint_url=src.source_url,
        publication_title=pub_title,
        publication_target=pub_title,
        publication_name=pub_title,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        source_id=src.id,
        active=True,
    )
    sess.add(tbl)
    sess.commit()
    return src, tbl


def test_normal_publication_title_update_preserves_source_publication_name(sqlite_session):
    sess, _ = sqlite_session
    src, tbl = _seed_source_and_table(sess, pub_name="Authoritative Source Metadata")

    ok = DashboardService.update_table_configuration(
        session=sess,
        table_id=tbl.id,
        table_name="Custom Display Name",
        organization="RBI",
        website_url=src.source_url,
        publication_title="Table No 3.6 State and bank group-wise classification of outstanding credit",
        frequency="DAILY",
        access_method="AUTO",
        publication_target="Table No 3.6 State and bank group-wise classification of outstanding credit",
    )
    sess.commit()

    assert ok is True
    assert tbl.table_name == "Custom Display Name"
    assert tbl.publication_title == "Table No 3.6 State and bank group-wise classification of outstanding credit"
    assert src.publication_name == "Authoritative Source Metadata"


def test_long_publication_title_exceeding_255_chars_succeeds(sqlite_session):
    sess, _ = sqlite_session
    src, tbl = _seed_source_and_table(sess, pub_name="")
    long_title = (
        "Table No 3.6 State and bank group-wise classification of outstanding credit of scheduled commercial banks "
        "according to occupation including regional rural banks and cooperative credit institutions across all states "
        "and union territories for annual statistical return March 2026"
    )
    assert len(long_title) > 255

    ok = DashboardService.update_table_configuration(
        session=sess,
        table_id=tbl.id,
        table_name=tbl.table_name,
        organization="RBI",
        website_url=src.source_url,
        publication_title=long_title,
        frequency="DAILY",
        access_method="AUTO",
        publication_target=long_title,
        publication_name=long_title,
    )
    sess.commit()

    assert ok is True
    assert tbl.publication_title == long_title
    assert src.publication_name == long_title


def test_prevents_duplicate_title_concatenation(sqlite_session):
    sess, _ = sqlite_session
    src, tbl = _seed_source_and_table(sess)
    single = "Table No 3.6 State and bank group-wise classification of outstanding credit of scheduled commercial banks according to occupation"
    doubled_space = f"{single} {single}"
    doubled_direct = f"{single}{single}"

    assert DashboardService._deduplicate_repeated_title(doubled_space) == single
    assert DashboardService._deduplicate_repeated_title(doubled_direct) == single

    DashboardService.update_table_configuration(
        session=sess,
        table_id=tbl.id,
        table_name=tbl.table_name,
        organization="RBI",
        website_url=src.source_url,
        publication_title=doubled_space,
        frequency="DAILY",
        access_method="AUTO",
        publication_target=doubled_space,
        publication_name=doubled_space,
    )
    sess.commit()

    assert tbl.publication_title == single
    assert tbl.publication_target == single
    assert tbl.publication_name == single


def test_failed_configuration_update_rolls_back_cleanly(sqlite_session):
    sess, _ = sqlite_session
    src, tbl = _seed_source_and_table(sess, pub_name="Intact Source Name", pub_title="Intact Title")

    def override_get_db():
        try:
            yield sess
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        resp = client.put(
            "/api/tables/158",
            json={
                "table_name": "Should Roll Back",
                "organization": "RBI",
                "source_url": src.source_url,
                "monitoring_endpoint_url": "not-a-valid-url",
                "publication_title": "Should Not Persist",
                "publication_target": "Should Not Persist",
                "frequency": "DAILY",
                "access_method": "AUTO",
                "publication_type": "EXCEL",
                "active": True,
            },
        )
        assert resp.status_code == 400
    finally:
        app.dependency_overrides.clear()

    sess.expire_all()
    refreshed_tbl = sess.get(HBSTable, tbl.id)
    refreshed_src = sess.get(Source, src.id)
    assert refreshed_tbl.table_name == "State-wise Credit to Industry by Scheduled Commercial Banks"
    assert refreshed_tbl.publication_title == "Intact Title"
    assert refreshed_src.publication_name == "Intact Source Name"


def test_sqlite_and_postgres_schema_compatibility(sqlite_session):
    _, sqlite_engine = sqlite_session
    assert isinstance(Source.__table__.c.publication_name.type, Text)
    _migrate_sqlite_schema(sqlite_engine)

    mock_pg_conn = MagicMock()
    mock_pg_conn.execute.return_value.scalar.return_value = "character varying"
    mock_pg_engine = MagicMock()
    mock_pg_engine.url = "postgresql+psycopg://user:pass@localhost/rbi_monitor"
    mock_pg_engine.connect.return_value.__enter__.return_value = mock_pg_conn

    with patch("database.database.get_engine", return_value=mock_pg_engine):
        _migrate_postgres_schema()

    executed_sql = [str(call.args[0]) for call in mock_pg_conn.execute.call_args_list]
    assert any("ALTER TABLE sources ALTER COLUMN publication_name TYPE TEXT" in s for s in executed_sql)
