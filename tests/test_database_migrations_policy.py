"""Tests verifying explicit Alembic migration policy and session safety."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from database import database as db_mod


def test_get_session_does_not_run_migrations():
    """Ordinary session creation must never invoke schema migration DDL."""
    mock_engine = MagicMock()
    mock_engine.url = "postgresql+psycopg://user:pass@localhost/rbi_monitor"
    mock_factory = MagicMock(return_value=MagicMock())

    orig_engine = db_mod._ENGINE
    orig_factory = db_mod._SESSION_FACTORY
    try:
        db_mod._ENGINE = mock_engine
        db_mod._SESSION_FACTORY = None
        with (
            patch.object(db_mod, "_migrate_schema") as mock_mig,
            patch.object(db_mod, "_migrate_postgres_schema") as mock_pg_mig,
            patch.object(db_mod, "sessionmaker", return_value=mock_factory),
        ):
            db_mod.get_session()
            mock_mig.assert_not_called()
            mock_pg_mig.assert_not_called()
    finally:
        db_mod._ENGINE = orig_engine
        db_mod._SESSION_FACTORY = orig_factory


def test_create_database_rejects_postgresql():
    """create_database() must refuse to run metadata.create_all() against PostgreSQL."""
    mock_engine = MagicMock()
    mock_engine.url = "postgresql+psycopg://user:pass@localhost/rbi_monitor"
    with patch.object(db_mod, "get_engine", return_value=mock_engine):
        with pytest.raises(RuntimeError, match="alembic upgrade head"):
            db_mod.create_database()


def test_apply_migrations_raises_on_alembic_failure_without_create_all_fallback():
    """Production migration failure must raise immediately without metadata.create_all() fallback."""
    mock_engine = MagicMock()
    mock_engine.url = "postgresql+psycopg://user:pass@localhost/rbi_monitor"
    with (
        patch.object(db_mod, "get_engine", return_value=mock_engine),
        patch("alembic.command.upgrade", side_effect=RuntimeError("migration boom")),
        patch.object(db_mod.Base.metadata, "create_all") as mock_create_all,
    ):
        with pytest.raises(RuntimeError, match="migration boom"):
            db_mod.apply_migrations()
        mock_create_all.assert_not_called()


def test_live_database_migration_status_helper_is_read_only():
    """get_migration_status() returns revision metadata without mutating schema."""
    status = db_mod.get_migration_status()
    assert "current_revision" in status
    assert "head_revision" in status
    assert "is_up_to_date" in status
    assert status["head_revision"] == "f1e21290c469"
