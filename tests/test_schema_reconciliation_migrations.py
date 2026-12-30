"""Milestone 1 verification tests: database schema and migration reconciliation.

Covers:
1. Alembic revision chain integrity (all 6 historical revisions preserved; single head).
2. Forward-only downgrade protection on f1e21290c469.
3. Fresh PostgreSQL creation via Alembic head matches SQLAlchemy ORM models
   (tables, columns, types, nullability, PKs, FKs, unique constraints, indexes).
4. PostgreSQL upgrades from historical revisions (9c1d3cdb7960, d5e6f7a8b9c0,
   e6f7a8b9c0d1, f7a8b9c0d1e2) using isolated disposable databases only.
5. Preservation of user-configured publication_type, access_method, URLs,
   acquisition settings, current hashes, publication snapshots, and baselines.
6. Pre-existing partially-migrated PostgreSQL tables (document_url NOT NULL,
   executed_at NOT NULL, missing content_hash / canonical_content_hash).
7. Fresh SQLite initialization, legacy SQLite upgrades, and repeated
   initialization without destructive configuration rewrites.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from database import database as db_mod
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
ALEMBIC_DIR = REPO_ROOT / "alembic"

EXPECTED_CHAIN = [
    ("9c1d3cdb7960", None),
    ("1eb0d9315a5c", "9c1d3cdb7960"),
    ("c4d8e92f1b0a", "1eb0d9315a5c"),
    ("d5e6f7a8b9c0", "c4d8e92f1b0a"),
    ("e6f7a8b9c0d1", "d5e6f7a8b9c0"),
    ("f7a8b9c0d1e2", "e6f7a8b9c0d1"),
    ("f1e21290c469", "f7a8b9c0d1e2"),
]

VALID_SHA_A = "a" * 64
VALID_SHA_B = "b" * 64
VALID_SHA_C = "c" * 64


def _make_alembic_cfg(database_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _get_disposable_pg_admin_url() -> str:
    """Resolve admin URL strictly for creating disposable test databases.

    Prefers explicit TEST_POSTGRES_ADMIN_URL. Falls back to DATABASE_URL only
    when it is a PostgreSQL URL and the database name explicitly indicates a
    disposable test database (contains 'test'). Never targets an application DB.
    """
    explicit = os.getenv("TEST_POSTGRES_ADMIN_URL", "").strip()
    if explicit:
        return explicit

    raw = os.getenv("DATABASE_URL", "").strip()
    if raw.startswith("postgresql"):
        parsed = make_url(raw)
        if parsed.database and "test" in parsed.database.lower():
            return parsed.set(database="postgres").render_as_string(hide_password=False)
    return ""


def test_disposable_pg_admin_url_preserves_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_POSTGRES_ADMIN_URL", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://postgres:postgres-secret@localhost:5432/rbi_monitor_test",
    )

    admin_url = make_url(_get_disposable_pg_admin_url())

    assert admin_url.database == "postgres"
    assert admin_url.password == "postgres-secret"


@pytest.fixture
def disposable_pg_url() -> Iterator[str]:
    """Create and tear down a brand-new disposable PostgreSQL database."""
    admin_url = _get_disposable_pg_admin_url()
    if not admin_url:
        pytest.fail(
            "Disposable PostgreSQL not configured. Set TEST_POSTGRES_ADMIN_URL "
            "(or a test DATABASE_URL containing 'test') to run PostgreSQL migration tests."
        )

    db_name = f"rbi_mig_test_{uuid.uuid4().hex[:12]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        target_url = make_url(admin_url).set(database=db_name).render_as_string(hide_password=False)
        yield target_url
    finally:
        with admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin_engine.dispose()


def _verify_pg_schema_matches_orm(engine: Engine) -> None:
    """Assert tables, columns, types, nullability, PKs, FKs, unique constraints, and indexes match ORM."""
    insp = inspect(engine)
    pg_tables = {t for t in insp.get_table_names() if t != "alembic_version"}
    orm_tables = set(Base.metadata.tables.keys())
    assert pg_tables == orm_tables, (
        f"Table mismatch: only_in_pg={sorted(pg_tables - orm_tables)}, "
        f"only_in_orm={sorted(orm_tables - pg_tables)}"
    )

    with engine.connect() as conn:
        ctx = MigrationContext.configure(
            conn,
            opts={"compare_type": True, "compare_server_default": False},
        )
        diffs = compare_metadata(ctx, Base.metadata)
        assert diffs == [], f"Alembic compare_metadata found schema drift: {diffs}"

    # Verify explicit FK actions, PKs, unique constraints, and indexes table by table
    for table_name, orm_table in sorted(Base.metadata.tables.items()):
        pg_pk = insp.get_pk_constraint(table_name).get("constrained_columns", [])
        orm_pk = [c.name for c in orm_table.primary_key.columns]
        assert pg_pk == orm_pk, f"PK mismatch on {table_name}: pg={pg_pk} orm={orm_pk}"

        pg_fks = {
            (
                tuple(fk["constrained_columns"]),
                fk["referred_table"],
                tuple(fk["referred_columns"]),
                ((fk.get("options") or {}).get("ondelete") or "").upper(),
            )
            for fk in insp.get_foreign_keys(table_name)
        }
        orm_fks = {
            (
                tuple(el.parent.name for el in fk_c.elements),
                fk_c.elements[0].column.table.name,
                tuple(el.column.name for el in fk_c.elements),
                (fk_c.ondelete or "").upper(),
            )
            for fk_c in orm_table.foreign_key_constraints
        }
        assert pg_fks == orm_fks, f"FK mismatch on {table_name}: pg={pg_fks} orm={orm_fks}"

        pg_indexes = {idx["name"]: idx for idx in insp.get_indexes(table_name)}
        pg_unique_cols = {tuple(sorted(uq["column_names"])) for uq in insp.get_unique_constraints(table_name)}
        pg_unique_cols |= {
            tuple(sorted(idx["column_names"]))
            for idx in pg_indexes.values()
            if idx.get("unique") and not (idx.get("dialect_options") or {}).get("postgresql_where")
        }
        orm_unique_cols = {
            tuple(sorted(c.name for c in uq.columns))
            for uq in orm_table.constraints
            if uq.__class__.__name__ == "UniqueConstraint"
        }
        orm_unique_cols |= {tuple([c.name]) for c in orm_table.columns if c.unique}
        assert orm_unique_cols.issubset(pg_unique_cols), (
            f"Missing unique enforcement on {table_name}: missing={orm_unique_cols - pg_unique_cols}, pg={pg_unique_cols}"
        )

        for orm_idx in orm_table.indexes:
            assert orm_idx.name in pg_indexes, f"Missing index {orm_idx.name} on {table_name}"
            pg_idx = pg_indexes[orm_idx.name]
            assert bool(pg_idx.get("unique")) == bool(orm_idx.unique), (
                f"Index uniqueness mismatch for {orm_idx.name}"
            )
            assert list(pg_idx.get("column_names") or []) == [c.name for c in orm_idx.columns], (
                f"Index columns mismatch for {orm_idx.name}"
            )


def _seed_pg_dataset_for_revision(engine: Engine, start_rev: str) -> dict[str, str | None]:
    """Seed representative non-AUTO configs, URLs, acquisition settings, snapshots, and baselines
    BEFORE upgrading from start_rev to head.
    """
    insp = inspect(engine)
    hbs_cols = {c["name"] for c in insp.get_columns("hbs_tables")}
    has_is_hidden = "is_hidden" in hbs_cols
    has_simplified = "current_hash" in hbs_cols
    has_snapshots = insp.has_table("publication_snapshots")

    now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    expected = {
        "source_url": "https://mospi.gov.in/data",
        "source_publication_type": "PDF",
        "source_access_method": "HTML",
        "source_api_url": "https://api.mospi.gov.in/cpi",
        "source_api_parameters": '{"series":"all"}',
        "source_api_status": "VERIFIED",
        "table_monitoring_endpoint_url": "https://mospi.gov.in/cpi/endpoint",
        "table_publication_type": "EXCEL",
        "table_access_method": "API",
        "table_publication_target": "CPI Combined",
        "table_publication_keywords": "cpi,consumer",
        "table_api_url": "https://api.mospi.gov.in/cpi/v1",
        "table_api_parameters": '{"base":2012}',
        "monitoring_state_sha256": VALID_SHA_A,
        "monitoring_history_hash": VALID_SHA_A,
        "table_current_hash": VALID_SHA_A,
        "snapshot_sha256": VALID_SHA_A if has_snapshots else None,
        "snapshot_content_hash": VALID_SHA_B if has_snapshots else None,
        "snapshot_document_url": "https://mospi.gov.in/cpi/nov2026.xlsx" if has_snapshots else None,
    }

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO sources (
                    id, source_name, organization, source_url, publication_name,
                    publication_type, frequency, access_method, api_url, api_parameters,
                    api_status, failure_count, active, created_at, updated_at
                ) VALUES (
                    1, 'MoSPI', 'Ministry of Statistics', :src_url, 'CPI Bulletin',
                    'PDF', 'MONTHLY', 'HTML', :src_api, :src_params,
                    'VERIFIED', 0, true, :now, :now
                )
                """
            ),
            {
                "src_url": expected["source_url"],
                "src_api": expected["source_api_url"],
                "src_params": expected["source_api_parameters"],
                "now": now,
            },
        )

        cols = [
            "id", "table_number", "table_name", "publication_name", "publication_type",
            "frequency", "access_method", "monitoring_endpoint_url", "publication_target",
            "publication_keywords", "api_url", "api_parameters", "api_status",
            "retry_count", "active", "source_id", "created_at", "updated_at",
        ]
        vals = [
            "10", "'001'", "'All-India CPI'", "'CPI Bulletin'", "'EXCEL'",
            "'MONTHLY'", "'API'", ":tbl_ep", ":tbl_target",
            ":tbl_kw", ":tbl_api", ":tbl_params", "'VERIFIED'",
            "0", "true", "1", ":now", ":now",
        ]
        params: dict = {
            "tbl_ep": expected["table_monitoring_endpoint_url"],
            "tbl_target": expected["table_publication_target"],
            "tbl_kw": expected["table_publication_keywords"],
            "tbl_api": expected["table_api_url"],
            "tbl_params": expected["table_api_parameters"],
            "now": now,
        }
        if has_is_hidden:
            cols.append("is_hidden")
            vals.append("false")
        if has_simplified:
            cols.extend([
                "organization", "website_url", "publication_title",
                "current_hash", "last_data_change_at", "last_check_status",
            ])
            vals.extend([
                "'Ministry of Statistics'", "'https://mospi.gov.in/cpi'",
                "'Consumer Price Index'", ":sha", ":now", "'NO_NEW_DATA'",
            ])
            params["sha"] = VALID_SHA_A

        conn.execute(
            text(f"INSERT INTO hbs_tables ({', '.join(cols)}) VALUES ({', '.join(vals)})"),
            params,
        )
        conn.execute(
            text(
                """
                INSERT INTO monitoring_state (id, table_id, table_number, current_sha256, updated_at)
                VALUES (1, 10, '001', :sha, :now)
                """
            ),
            {"sha": VALID_SHA_A, "now": now},
        )
        conn.execute(
            text(
                """
                INSERT INTO monitoring_history (
                    id, hbs_table_id, source_id, status, latest_publication_title,
                    publication_period, hash_value, detected_at, last_checked, created_at, updated_at
                ) VALUES (
                    1, 10, 1, 'NO_NEW_DATA', 'CPI Nov 2026', '2026-11', :sha, :now, :now, :now, :now
                )
                """
            ),
            {"sha": VALID_SHA_A, "now": now},
        )
        if has_snapshots:
            conn.execute(
                text(
                    """
                    INSERT INTO publication_snapshots (
                        id, hbs_table_id, publication_label, publication_period, document_url,
                        document_type, sha256, content_hash, discovered_at, is_current,
                        acquisition_method, created_at, updated_at
                    ) VALUES (
                        1, 10, 'CPI Nov 2026', '2026-11', :doc_url,
                        'EXCEL', :sha, :csha, :now, true, 'API', :now, :now
                    )
                    """
                ),
                {
                    "doc_url": expected["snapshot_document_url"],
                    "sha": VALID_SHA_A,
                    "csha": VALID_SHA_B,
                    "now": now,
                },
            )
    return expected


def _seed_pg_e6f7_dataset(engine: Engine) -> None:
    """Seed representative user configurations, URLs, hashes, snapshots, and baselines at e6f7a8b9c0d1."""
    _seed_pg_dataset_for_revision(engine, "e6f7a8b9c0d1")


def _assert_pg_urls_and_baselines_preserved(engine: Engine, expected: dict[str, str | None]) -> None:
    with engine.connect() as conn:
        src = conn.execute(
            text("SELECT source_url, api_url, api_parameters, api_status FROM sources WHERE id = 1")
        ).mappings().one()
        assert src["source_url"] == expected["source_url"]
        assert src["api_url"] == expected["source_api_url"]
        assert src["api_parameters"] == expected["source_api_parameters"]
        assert src["api_status"] == expected["source_api_status"]

        tbl = conn.execute(
            text(
                "SELECT monitoring_endpoint_url, publication_target, publication_keywords, "
                "api_url, api_parameters, current_hash FROM hbs_tables WHERE id = 10"
            )
        ).mappings().one()
        assert tbl["monitoring_endpoint_url"] == expected["table_monitoring_endpoint_url"]
        assert tbl["publication_target"] == expected["table_publication_target"]
        assert tbl["publication_keywords"] == expected["table_publication_keywords"]
        assert tbl["api_url"] == expected["table_api_url"]
        assert tbl["api_parameters"] == expected["table_api_parameters"]
        assert tbl["current_hash"] == expected["table_current_hash"]

        ms = conn.execute(
            text("SELECT current_sha256 FROM monitoring_state WHERE table_id = 10")
        ).scalar_one()
        assert ms == expected["monitoring_state_sha256"]

        hist = conn.execute(
            text("SELECT status, hash_value FROM monitoring_history WHERE id = 1")
        ).mappings().one()
        assert hist["status"] == "NO_NEW_DATA"
        assert hist["hash_value"] == expected["monitoring_history_hash"]

        if expected["snapshot_sha256"] is not None:
            snap = conn.execute(
                text("SELECT sha256, content_hash, document_url FROM publication_snapshots WHERE id = 1")
            ).mappings().one()
            assert snap["sha256"] == expected["snapshot_sha256"]
            assert snap["content_hash"] == expected["snapshot_content_hash"]
            assert snap["document_url"] == expected["snapshot_document_url"]


def _assert_pg_types_preserved(engine: Engine, expected: dict[str, str | None]) -> None:
    with engine.connect() as conn:
        src = conn.execute(
            text("SELECT publication_type, access_method FROM sources WHERE id = 1")
        ).mappings().one()
        assert src["publication_type"] == expected["source_publication_type"]
        assert src["access_method"] == expected["source_access_method"]

        tbl = conn.execute(
            text("SELECT publication_type, access_method FROM hbs_tables WHERE id = 10")
        ).mappings().one()
        assert tbl["publication_type"] == expected["table_publication_type"]
        assert tbl["access_method"] == expected["table_access_method"]


def _assert_pg_e6f7_dataset_preserved(engine: Engine) -> None:
    with engine.connect() as conn:
        src = conn.execute(
            text(
                "SELECT source_url, publication_type, access_method, api_url, api_parameters, api_status "
                "FROM sources WHERE id = 1"
            )
        ).mappings().one()
        assert src["source_url"] == "https://mospi.gov.in/data"
        assert src["publication_type"] == "PDF"
        assert src["access_method"] == "HTML"
        assert src["api_url"] == "https://api.mospi.gov.in/cpi"
        assert src["api_parameters"] == '{"series":"all"}'
        assert src["api_status"] == "VERIFIED"

        tbl = conn.execute(
            text(
                "SELECT website_url, monitoring_endpoint_url, publication_type, access_method, "
                "publication_target, publication_keywords, api_url, api_parameters, current_hash "
                "FROM hbs_tables WHERE id = 10"
            )
        ).mappings().one()
        assert tbl["website_url"] == "https://mospi.gov.in/cpi"
        assert tbl["monitoring_endpoint_url"] == "https://mospi.gov.in/cpi/endpoint"
        assert tbl["publication_type"] == "EXCEL"
        assert tbl["access_method"] == "API"
        assert tbl["publication_target"] == "CPI Combined"
        assert tbl["publication_keywords"] == "cpi,consumer"
        assert tbl["api_url"] == "https://api.mospi.gov.in/cpi/v1"
        assert tbl["api_parameters"] == '{"base":2012}'
        assert tbl["current_hash"] == VALID_SHA_A

        ms = conn.execute(
            text("SELECT current_sha256 FROM monitoring_state WHERE table_id = 10")
        ).scalar_one()
        assert ms == VALID_SHA_A

        snap = conn.execute(
            text("SELECT sha256, content_hash, document_url FROM publication_snapshots WHERE id = 1")
        ).mappings().one()
        assert snap["sha256"] == VALID_SHA_A
        assert snap["content_hash"] == VALID_SHA_B
        assert snap["document_url"] == "https://mospi.gov.in/cpi/nov2026.xlsx"

        hist = conn.execute(
            text("SELECT status, hash_value FROM monitoring_history WHERE id = 1")
        ).mappings().one()
        assert hist["status"] == "NO_NEW_DATA"
        assert hist["hash_value"] == VALID_SHA_A


# ============================================================================
# 1. Alembic History Chain & Forward-Only Contract
# ============================================================================


def test_alembic_preserves_six_historical_revisions_with_single_head():
    cfg = _make_alembic_cfg("sqlite:///:memory:")
    script_dir = ScriptDirectory.from_config(cfg)

    heads = script_dir.get_heads()
    assert heads == ["f1e21290c469"]

    revisions = [(rev.revision, rev.down_revision) for rev in script_dir.walk_revisions()]
    revisions.reverse()
    assert revisions == EXPECTED_CHAIN


def test_reconcile_migration_downgrade_is_forward_only():
    cfg = _make_alembic_cfg("sqlite:///:memory:")
    script_dir = ScriptDirectory.from_config(cfg)
    rev = script_dir.get_revision("f1e21290c469")
    assert rev is not None
    with pytest.raises(NotImplementedError, match="forward-only"):
        rev.module.downgrade()


# ============================================================================
# 2. PostgreSQL Fresh Creation & Upgrade Verification (Disposable DBs)
# ============================================================================


def test_postgres_fresh_upgrade_head_matches_orm_and_accepts_full_enums(disposable_pg_url: str):
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "head")

    engine = create_engine(disposable_pg_url)
    try:
        _verify_pg_schema_matches_orm(engine)

        # Verify widened enum columns accept long values without truncation
        SessionLocal = sessionmaker(bind=engine)
        with SessionLocal() as session:
            src = Source(
                source_name="Dashboard Portal",
                organization="RBI",
                source_url="https://dbie.rbi.org.in",
                publication_name="Long publication name " * 30,
                publication_type=PublicationType.INTERACTIVE_DASHBOARD,
                access_method=AccessMethod.INTERACTIVE_BROWSER,
                frequency=UpdateFrequency.DAILY,
            )
            session.add(src)
            session.flush()

            tbl = HBSTable(
                table_number="901",
                table_name="Interactive Table",
                organization="RBI",
                website_url="https://dbie.rbi.org.in",
                publication_title="DBIE Dashboard",
                publication_type=PublicationType.INTERACTIVE_DASHBOARD,
                access_method=AccessMethod.PUBLICATION_LISTING,
                source_id=src.id,
            )
            session.add(tbl)
            session.flush()

            hist = MonitoringHistory(
                hbs_table_id=tbl.id,
                source_id=src.id,
                status=MonitoringStatus.METADATA_VALIDATION_FAILED,
            )
            session.add(hist)
            snap = PublicationSnapshot(
                hbs_table_id=tbl.id,
                publication_period="2026-12",
                document_url=None,
                sha256=VALID_SHA_C,
                content_hash=VALID_SHA_A,
                is_current=True,
            )
            session.add(snap)
            session.commit()

            # Verify partial unique index prevents duplicate is_current=True snapshot
            dup = PublicationSnapshot(
                hbs_table_id=tbl.id,
                publication_period="2026-12",
                document_url=None,
                sha256=VALID_SHA_B,
                is_current=True,
            )
            session.add(dup)
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            # Verify deleting source sets hbs_tables.source_id = NULL instead of deleting hbs_tables
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM sources WHERE id = :sid"), {"sid": src.id})
                remaining_sid = conn.execute(
                    text("SELECT source_id FROM hbs_tables WHERE id = :tid"),
                    {"tid": tbl.id},
                ).scalar_one()
                assert remaining_sid is None
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "start_rev",
    ["9c1d3cdb7960", "1eb0d9315a5c", "c4d8e92f1b0a", "d5e6f7a8b9c0", "e6f7a8b9c0d1", "f7a8b9c0d1e2"],
)
def test_postgres_upgrade_from_each_existing_revision_matches_orm(disposable_pg_url: str, start_rev: str):
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, start_rev)
    command.upgrade(cfg, "head")

    engine = create_engine(disposable_pg_url)
    try:
        _verify_pg_schema_matches_orm(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "start_rev",
    ["c4d8e92f1b0a", "d5e6f7a8b9c0", "e6f7a8b9c0d1", "f7a8b9c0d1e2"],
)
def test_postgres_populated_upgrade_preserves_config_and_baselines(disposable_pg_url: str, start_rev: str):
    """Non-AUTO configs seeded at or after c4d8e92f1b0a survive upgrade to head unchanged."""
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, start_rev)

    engine = create_engine(disposable_pg_url)
    try:
        expected = _seed_pg_dataset_for_revision(engine, start_rev)
        command.upgrade(cfg, "head")
        _assert_pg_urls_and_baselines_preserved(engine, expected)
        _assert_pg_types_preserved(engine, expected)
        _verify_pg_schema_matches_orm(engine)

        # Repeated upgrade head is a safe no-op
        command.upgrade(cfg, "head")
        _assert_pg_urls_and_baselines_preserved(engine, expected)
        _assert_pg_types_preserved(engine, expected)
    finally:
        engine.dispose()


@pytest.mark.parametrize("start_rev", ["9c1d3cdb7960", "1eb0d9315a5c"])
def test_postgres_pre_c4d8_populated_upgrade_blocked_without_partial_changes(
    disposable_pg_url: str, start_rev: str
):
    """Fail-closed guard blocks upgrades crossing c4d8e92f1b0a on populated pre-c4d8 DBs.

    Verifies:
    - RuntimeError reports current revision, affected table/column counts, and safe next steps.
    - No migration step runs and alembic_version remains at start_rev (no partial changes).
    - Original non-AUTO publication_type, access_method, URLs, API settings, and baselines
      remain completely unchanged.
    - Repeated upgrade attempts fail identically with the same clean state.
    """
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, start_rev)

    engine = create_engine(disposable_pg_url)
    try:
        expected = _seed_pg_dataset_for_revision(engine, start_rev)
        before_tables = set(inspect(engine).get_table_names())
        before_hbs_cols = {c["name"] for c in inspect(engine).get_columns("hbs_tables")}

        # Attempt 1 and Attempt 2 must both abort cleanly with identical state
        for _attempt in (1, 2):
            with pytest.raises(RuntimeError) as exc_info:
                command.upgrade(cfg, "head")
            msg = str(exc_info.value)
            assert "c4d8e92f1b0a" in msg
            assert f"Current revision: {start_rev}" in msg
            assert "sources: access_method=1, publication_type=1" in msg
            assert "hbs_tables: access_method=1, publication_type=1" in msg
            assert "docs/migration-runbook.md" in msg
            assert "stamp head" in msg

            with engine.connect() as conn:
                current_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert current_rev == start_rev

            after_tables = set(inspect(engine).get_table_names())
            after_hbs_cols = {c["name"] for c in inspect(engine).get_columns("hbs_tables")}
            assert after_tables == before_tables
            assert after_hbs_cols == before_hbs_cols
            _assert_pg_types_preserved(engine, expected)

            with engine.connect() as conn:
                src = conn.execute(
                    text("SELECT source_url, api_url, api_parameters, api_status FROM sources WHERE id = 1")
                ).mappings().one()
                assert src["source_url"] == expected["source_url"]
                assert src["api_url"] == expected["source_api_url"]
                assert src["api_parameters"] == expected["source_api_parameters"]
                assert src["api_status"] == expected["source_api_status"]

                tbl = conn.execute(
                    text(
                        "SELECT monitoring_endpoint_url, publication_target, publication_keywords, "
                        "api_url, api_parameters FROM hbs_tables WHERE id = 10"
                    )
                ).mappings().one()
                assert tbl["monitoring_endpoint_url"] == expected["table_monitoring_endpoint_url"]
                assert tbl["publication_target"] == expected["table_publication_target"]
                assert tbl["publication_keywords"] == expected["table_publication_keywords"]
                assert tbl["api_url"] == expected["table_api_url"]
                assert tbl["api_parameters"] == expected["table_api_parameters"]

                ms = conn.execute(
                    text("SELECT current_sha256 FROM monitoring_state WHERE table_id = 10")
                ).scalar_one()
                assert ms == expected["monitoring_state_sha256"]

                mh = conn.execute(
                    text("SELECT hash_value FROM monitoring_history WHERE id = 1")
                ).scalar_one()
                assert mh == expected["monitoring_history_hash"]
    finally:
        engine.dispose()


def test_postgres_pre_c4d8_upgrade_not_crossing_c4d8_succeeds_then_c4d8_aborts(disposable_pg_url: str):
    """Upgrading 9c1d3cdb7960 -> 1eb0d9315a5c does not cross c4d8e92f1b0a and succeeds,
    then targeting c4d8e92f1b0a aborts with zero changes."""
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "9c1d3cdb7960")

    engine = create_engine(disposable_pg_url)
    try:
        expected = _seed_pg_dataset_for_revision(engine, "9c1d3cdb7960")

        # Does NOT cross c4d8e92f1b0a -> allowed
        command.upgrade(cfg, "1eb0d9315a5c")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "1eb0d9315a5c"
        _assert_pg_types_preserved(engine, expected)

        # Now targeting c4d8e92f1b0a directly -> blocked
        with pytest.raises(RuntimeError, match="c4d8e92f1b0a"):
            command.upgrade(cfg, "c4d8e92f1b0a")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "1eb0d9315a5c"
        _assert_pg_types_preserved(engine, expected)
    finally:
        engine.dispose()


def test_postgres_pre_c4d8_auto_only_rows_upgrade_succeeds(disposable_pg_url: str):
    """Populated pre-c4d8 DB whose rows are already AUTO upgrades cleanly to head."""
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "1eb0d9315a5c")
    now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    engine = create_engine(disposable_pg_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO sources (
                        id, source_name, organization, source_url, publication_name,
                        publication_type, frequency, access_method, api_status,
                        failure_count, active, created_at, updated_at
                    ) VALUES (
                        1, 'Auto Source', 'RBI', 'https://rbi.org.in', 'Auto Pub',
                        'AUTO', 'DAILY', 'AUTO', 'UNKNOWN', 0, true, :now, :now
                    )
                    """
                ),
                {"now": now},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO hbs_tables (
                        id, table_number, table_name, publication_type, access_method,
                        retry_count, active, is_hidden, source_id, created_at, updated_at
                    ) VALUES (
                        10, '001', 'Auto Table', 'AUTO', 'AUTO', 0, true, false, 1, :now, :now
                    )
                    """
                ),
                {"now": now},
            )
        command.upgrade(cfg, "head")
        _verify_pg_schema_matches_orm(engine)
    finally:
        engine.dispose()


def test_postgres_pre_c4d8_guard_blocks_when_only_one_table_has_non_auto(disposable_pg_url: str):
    """Even a single non-AUTO column in either sources or hbs_tables blocks upgrade."""
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "1eb0d9315a5c")
    now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    engine = create_engine(disposable_pg_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO sources (
                        id, source_name, organization, source_url, publication_name,
                        publication_type, frequency, access_method, api_status,
                        failure_count, active, created_at, updated_at
                    ) VALUES (
                        1, 'Auto Source', 'RBI', 'https://rbi.org.in', 'Auto Pub',
                        'AUTO', 'DAILY', 'AUTO', 'UNKNOWN', 0, true, :now, :now
                    )
                    """
                ),
                {"now": now},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO hbs_tables (
                        id, table_number, table_name, publication_type, access_method,
                        retry_count, active, is_hidden, source_id, created_at, updated_at
                    ) VALUES (
                        10, '001', 'Mixed Table', 'AUTO', 'Excel', 0, true, false, 1, :now, :now
                    )
                    """
                ),
                {"now": now},
            )
        with pytest.raises(RuntimeError) as exc_info:
            command.upgrade(cfg, "head")
        msg = str(exc_info.value)
        assert "hbs_tables: access_method=1" in msg
        assert "sources:" not in msg
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "1eb0d9315a5c"
            acc = conn.execute(text("SELECT access_method FROM hbs_tables WHERE id = 10")).scalar_one()
            assert acc == "Excel"
    finally:
        engine.dispose()


def test_postgres_upgrade_from_e6f7_and_f7a8_preserves_all_user_data(disposable_pg_url: str):
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "e6f7a8b9c0d1")

    engine = create_engine(disposable_pg_url)
    try:
        _seed_pg_e6f7_dataset(engine)
        command.upgrade(cfg, "head")
        _assert_pg_e6f7_dataset_preserved(engine)
        _verify_pg_schema_matches_orm(engine)

        # Repeated upgrade head is a safe no-op
        command.upgrade(cfg, "head")
        _assert_pg_e6f7_dataset_preserved(engine)
    finally:
        engine.dispose()


def test_postgres_upgrade_handles_preexisting_legacy_tables_idempotently(disposable_pg_url: str):
    """Simulate a DB that already had pre-Alembic tables with stricter legacy nullability."""
    cfg = _make_alembic_cfg(disposable_pg_url)
    command.upgrade(cfg, "f7a8b9c0d1e2")

    engine = create_engine(disposable_pg_url)
    try:
        _seed_pg_e6f7_dataset(engine)
        with engine.begin() as conn:
            # Make publication_snapshots.document_url NOT NULL and drop content_hash
            conn.execute(text("ALTER TABLE publication_snapshots DROP COLUMN content_hash"))
            conn.execute(text("ALTER TABLE publication_snapshots ALTER COLUMN document_url SET NOT NULL"))
            # Create legacy daily_table_executions without worker/lease cols and with executed_at NOT NULL
            conn.execute(
                text(
                    """
                    CREATE TABLE daily_table_executions (
                        id SERIAL PRIMARY KEY,
                        table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                        monitoring_date DATE NOT NULL,
                        execution_key VARCHAR(64) NOT NULL UNIQUE,
                        status VARCHAR(50) NOT NULL DEFAULT 'PENDING',
                        executed_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        updated_at TIMESTAMP WITH TIME ZONE NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO daily_table_executions (
                        table_id, monitoring_date, execution_key, status, executed_at, created_at, updated_at
                    ) VALUES (
                        10, :d, 'exec-key-1', 'COMPLETED', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                ),
                {"d": date(2026, 12, 1)},
            )

        command.upgrade(cfg, "head")
        _verify_pg_schema_matches_orm(engine)

        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT execution_key, status, retry_count FROM daily_table_executions")
            ).mappings().one()
            assert row["execution_key"] == "exec-key-1"
            assert row["status"] == "COMPLETED"
            assert row["retry_count"] == 0

            ps_cols = {c["name"]: c for c in inspect(conn).get_columns("publication_snapshots")}
            assert "content_hash" in ps_cols
            assert ps_cols["document_url"]["nullable"] is True
    finally:
        engine.dispose()


# ============================================================================
# 3. SQLite Fresh Init, Legacy Upgrade & Repeated Init (No Destructive Rewrites)
# ============================================================================


def test_sqlite_fresh_init_and_repeated_init_preserve_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "fresh_sqlite_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    monkeypatch.setattr(db_mod.settings, "database_url", db_url)
    db_mod.reset_engine()
    try:
        db_mod.create_database()
        engine = db_mod.get_engine()
        insp = inspect(engine)
        assert set(insp.get_table_names()) >= set(Base.metadata.tables.keys())

        # Verify no destructive auto-override marker was written
        with engine.connect() as conn:
            markers = conn.execute(text("SELECT marker FROM schema_migration_markers")).scalars().all()
            assert "all_tables_auto_override_v2" not in markers

        # Insert user-configured records including DAILY with explicit expected_release_month/day
        SessionLocal = sessionmaker(bind=engine)
        with SessionLocal() as session:
            src = Source(
                source_name="Manual Source",
                organization="RBI",
                source_url="https://rbi.org.in/manual",
                publication_name="Manual Pub",
                publication_type=PublicationType.PDF,
                access_method=AccessMethod.HTML,
                frequency=UpdateFrequency.DAILY,
                expected_release_month=6,
                expected_release_day=15,
            )
            session.add(src)
            session.flush()
            tbl = HBSTable(
                table_number="101",
                table_name="Manual Table",
                organization="RBI",
                website_url="https://rbi.org.in/manual",
                publication_title="Manual Pub",
                publication_type=PublicationType.INTERACTIVE_DASHBOARD,
                access_method=AccessMethod.DASHBOARD,
                monitoring_endpoint_url="https://rbi.org.in/manual/endpoint",
                frequency=UpdateFrequency.DAILY,
                expected_release_month=6,
                expected_release_day=15,
                current_hash=VALID_SHA_A,
                source_id=src.id,
            )
            session.add(tbl)
            session.flush()
            session.add(
                MonitoringState(table_id=tbl.id, table_number="101", current_sha256=VALID_SHA_A)
            )
            session.add(
                PublicationSnapshot(
                    hbs_table_id=tbl.id,
                    publication_period="2026-12",
                    document_url="https://rbi.org.in/manual/file.pdf",
                    sha256=VALID_SHA_A,
                    content_hash=VALID_SHA_B,
                    is_current=True,
                )
            )
            session.commit()

        # Re-run initialization repeatedly
        db_mod.create_database()
        db_mod._migrate_sqlite_schema(engine)

        with engine.connect() as conn:
            src_row = conn.execute(
                text(
                    "SELECT publication_type, access_method, expected_release_month, expected_release_day, source_url "
                    "FROM sources WHERE source_name = 'Manual Source'"
                )
            ).mappings().one()
            assert src_row["publication_type"] == "PDF"
            assert src_row["access_method"] == "HTML"
            assert src_row["expected_release_month"] == 6
            assert src_row["expected_release_day"] == 15
            assert src_row["source_url"] == "https://rbi.org.in/manual"

            tbl_row = conn.execute(
                text(
                    "SELECT publication_type, access_method, expected_release_month, expected_release_day, "
                    "monitoring_endpoint_url, current_hash FROM hbs_tables WHERE table_number = '101'"
                )
            ).mappings().one()
            assert tbl_row["publication_type"] == "INTERACTIVE_DASHBOARD"
            assert tbl_row["access_method"] == "DASHBOARD"
            assert tbl_row["expected_release_month"] == 6
            assert tbl_row["expected_release_day"] == 15
            assert tbl_row["monitoring_endpoint_url"] == "https://rbi.org.in/manual/endpoint"
            assert tbl_row["current_hash"] == VALID_SHA_A

            snap_row = conn.execute(
                text("SELECT sha256, content_hash FROM publication_snapshots")
            ).mappings().one()
            assert snap_row["sha256"] == VALID_SHA_A
            assert snap_row["content_hash"] == VALID_SHA_B
    finally:
        db_mod.reset_engine()


def test_sqlite_legacy_upgrade_without_snapshots_or_state_preserves_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "legacy_sqlite_test.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    legacy_engine = create_engine(db_url)
    with legacy_engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_name VARCHAR(255) NOT NULL,
                    organization VARCHAR(255) NOT NULL,
                    source_url VARCHAR(1024) NOT NULL,
                    publication_name VARCHAR(255),
                    publication_type VARCHAR(20),
                    access_method VARCHAR(20),
                    frequency VARCHAR(20),
                    active BOOLEAN DEFAULT 1
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE hbs_tables (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_number VARCHAR(20) UNIQUE NOT NULL,
                    table_name VARCHAR(500) NOT NULL,
                    publication_type VARCHAR(20),
                    access_method VARCHAR(20),
                    source_id INTEGER REFERENCES sources(id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE monitoring_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER REFERENCES sources(id),
                    status VARCHAR(50) NOT NULL,
                    hash_value VARCHAR(64),
                    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO sources (id, source_name, organization, source_url, publication_name, publication_type, access_method, frequency) "
                "VALUES (1, 'Legacy Src', 'RBI', 'https://rbi.org.in/legacy', 'Legacy Pub', 'EXCEL', 'API', 'MONTHLY')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO hbs_tables (id, table_number, table_name, publication_type, access_method, source_id) "
                "VALUES (10, '042', 'Legacy Table', 'PDF', 'HTML', 1)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO monitoring_history (id, source_id, status, hash_value) "
                f"VALUES (100, 1, 'NO_NEW_DATA', '{VALID_SHA_A}')"
            )
        )
    legacy_engine.dispose()

    monkeypatch.setattr(db_mod.settings, "database_url", db_url)
    db_mod.reset_engine()
    try:
        db_mod.create_database()
        engine = db_mod.get_engine()
        with engine.connect() as conn:
            src_row = conn.execute(
                text("SELECT publication_type, access_method, source_url FROM sources WHERE id = 1")
            ).mappings().one()
            assert src_row["publication_type"] == "EXCEL"
            assert src_row["access_method"] == "API"
            assert src_row["source_url"] == "https://rbi.org.in/legacy"

            tbl_row = conn.execute(
                text(
                    "SELECT publication_type, access_method, monitoring_endpoint_url, organization, website_url, publication_title "
                    "FROM hbs_tables WHERE id = 10"
                )
            ).mappings().one()
            assert tbl_row["publication_type"] == "PDF"
            assert tbl_row["access_method"] == "HTML"
            assert tbl_row["monitoring_endpoint_url"] == "https://rbi.org.in/legacy"
            assert tbl_row["organization"] == "RBI"
            assert tbl_row["website_url"] == "https://rbi.org.in/legacy"
            assert tbl_row["publication_title"] == "Legacy Pub"

            hist_row = conn.execute(
                text("SELECT hbs_table_id, hash_value FROM monitoring_history WHERE id = 100")
            ).mappings().one()
            assert hist_row["hbs_table_id"] == 10
            assert hist_row["hash_value"] == VALID_SHA_A

            # Confirm all ORM tables exist after legacy upgrade
            assert set(Base.metadata.tables.keys()).issubset(set(inspect(conn).get_table_names()))
    finally:
        db_mod.reset_engine()
