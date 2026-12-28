"""Database connection and session management utilities.

This module provides SQLAlchemy engine creation, session factory management,
database initialization utilities, health checks, and a context manager for
transaction-safe database access.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from config.settings import settings
from database.models import Base

logger = logging.getLogger(__name__)

_ENGINE: Optional[Engine] = None
_SESSION_FACTORY: Optional[sessionmaker[Session]] = None


def get_engine() -> Engine:
    """Create and cache the SQLAlchemy engine.

    Returns:
        Engine: A configured SQLAlchemy engine instance.
    """
    global _ENGINE

    if _ENGINE is None:
        engine_kwargs = {
            "pool_pre_ping": True,
            "echo": False,
            "future": True,
        }
        if str(settings.database_url).startswith("sqlite"):
            engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        else:
            engine_kwargs["pool_size"] = settings.db_pool_size
            engine_kwargs["max_overflow"] = settings.db_max_overflow
            engine_kwargs["pool_timeout"] = settings.db_pool_timeout
            engine_kwargs["pool_recycle"] = settings.db_pool_recycle

        _ENGINE = create_engine(
            settings.database_url,
            **engine_kwargs,
        )
        logger.info("Database engine initialized with URL: %s", getattr(settings, "database_url_masked", settings.database_url))

    return _ENGINE


def reset_engine() -> None:
    """Dispose and clear cached engine and session factory (useful for migrations/testing)."""
    global _ENGINE, _SESSION_FACTORY
    if _ENGINE is not None:
        _ENGINE.dispose()
        _ENGINE = None
    _SESSION_FACTORY = None
    logger.debug("Database engine and session factory reset.")


def get_session() -> Session:
    """Create and cache a SQLAlchemy session factory.

    Session creation never mutates database schemas; apply PostgreSQL schema
    changes explicitly via ``alembic upgrade head``.

    Returns:
        Session: A SQLAlchemy session instance.
    """
    global _SESSION_FACTORY

    if _SESSION_FACTORY is None:
        _SESSION_FACTORY = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            autocommit=False,
            future=True,
        )
        logger.debug("Database session factory initialized.")

    return _SESSION_FACTORY()


def _migrate_sqlite_schema(target_engine=None) -> None:
    """Safely migrate SQLite database schema without dropping tables or deleting data."""
    engine = target_engine or get_engine()
    if not str(engine.url).startswith("sqlite"):
        return

    try:
        with engine.connect() as conn:
            existing_tables = {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()
            }

            # 1. Check existing columns of sources
            if "sources" in existing_tables:
                source_cols = {
                    r[1] for r in conn.execute(text("PRAGMA table_info(sources)")).fetchall()
                }
                new_source_cols = [
                    ("access_method", "VARCHAR(20) DEFAULT 'AUTO'"),
                    ("api_url", "VARCHAR(1024)"),
                    ("api_parameters", "TEXT"),
                    ("api_status", "VARCHAR(20) DEFAULT 'UNKNOWN'"),
                    ("api_last_verified_at", "TIMESTAMP"),
                    ("last_checked_at", "TIMESTAMP"),
                    ("next_check_at", "TIMESTAMP"),
                ]
                for col_name, col_type in new_source_cols:
                    if col_name not in source_cols:
                        try:
                            conn.execute(text(f"ALTER TABLE sources ADD COLUMN {col_name} {col_type}"))
                            logger.info("Migrated schema: Added column sources.%s", col_name)
                        except Exception as col_exc:
                            if "duplicate column name" in str(col_exc).lower():
                                logger.debug("Column sources.%s already exists.", col_name)
                            else:
                                logger.exception("Failed to add column sources.%s: %s", col_name, col_exc)
                                raise

            # 2. Check existing columns of hbs_tables
            if "hbs_tables" in existing_tables:
                existing_cols = {
                    r[1] for r in conn.execute(text("PRAGMA table_info(hbs_tables)")).fetchall()
                }
                new_cols = [
                    ("organization", "VARCHAR(255) DEFAULT 'Reserve Bank of India'"),
                    ("website_url", "VARCHAR(2048) DEFAULT ''"),
                    ("publication_title", "VARCHAR(500) DEFAULT ''"),
                    ("current_hash", "VARCHAR(64)"),
                    ("last_data_change_at", "TIMESTAMP"),
                    ("last_check_status", "VARCHAR(50) DEFAULT 'NO_NEW_DATA'"),
                    ("publication_name", "VARCHAR(500)"),
                    ("publication_type", "VARCHAR(20) DEFAULT 'AUTO'"),
                    ("frequency", "VARCHAR(20)"),
                    ("expected_release_month", "INTEGER"),
                    ("expected_release_day", "INTEGER"),
                    ("active", "BOOLEAN DEFAULT 1"),
                    ("access_method", "VARCHAR(20) DEFAULT 'AUTO'"),
                    ("monitoring_endpoint_url", "VARCHAR(1024)"),
                    ("publication_target", "VARCHAR(500)"),
                    ("publication_section", "VARCHAR(255)"),
                    ("publication_variant", "VARCHAR(255)"),
                    ("publication_keywords", "VARCHAR(500)"),
                    ("publication_exclude_keywords", "VARCHAR(500)"),
                    ("api_url", "VARCHAR(1024)"),
                    ("api_parameters", "TEXT"),
                    ("dashboard_parameters", "TEXT"),
                    ("publication_parameters", "TEXT"),
                    ("current_content_hash", "VARCHAR(64)"),
                    ("api_status", "VARCHAR(20) DEFAULT 'UNKNOWN'"),
                    ("api_last_verified_at", "TIMESTAMP"),
                    ("last_checked_at", "TIMESTAMP"),
                    ("next_check_at", "TIMESTAMP"),
                    ("reporting_period", "VARCHAR(100)"),
                    ("source_published_at", "TIMESTAMP"),
                    ("source_last_updated_at", "TIMESTAMP"),
                    ("source_date_type", "VARCHAR(50)"),
                    ("source_date_confidence", "FLOAT"),
                    ("source_date_evidence", "VARCHAR(500)"),
                    ("first_detected_at", "TIMESTAMP"),
                    ("last_content_change_detected_at", "TIMESTAMP"),
                    ("last_successful_download_at", "TIMESTAMP"),
                ]
                for col_name, col_type in new_cols:
                    if col_name not in existing_cols:
                        try:
                            conn.execute(text(f"ALTER TABLE hbs_tables ADD COLUMN {col_name} {col_type}"))
                            logger.info("Migrated schema: Added column hbs_tables.%s", col_name)
                        except Exception as col_exc:
                            if "duplicate column name" in str(col_exc).lower():
                                logger.debug("Column hbs_tables.%s already exists.", col_name)
                            else:
                                logger.exception("Failed to add column hbs_tables.%s: %s", col_name, col_exc)
                                raise

                if "sources" in existing_tables:
                    # Safe backfill for monitoring_endpoint_url: default to linked source_url if not set
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET monitoring_endpoint_url = (
                            SELECT source_url FROM sources WHERE sources.id = hbs_tables.source_id
                        )
                        WHERE monitoring_endpoint_url IS NULL
                    """))

                    # Safe backfill for simplified logical structure
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET organization = COALESCE(
                                (SELECT organization FROM sources WHERE sources.id = hbs_tables.source_id),
                                'Reserve Bank of India'
                            ),
                            website_url = COALESCE(
                                monitoring_endpoint_url,
                                (SELECT source_url FROM sources WHERE sources.id = hbs_tables.source_id),
                                ''
                            ),
                            publication_title = COALESCE(
                                publication_target,
                                publication_name,
                                (SELECT publication_name FROM sources WHERE sources.id = hbs_tables.source_id),
                                table_name
                            )
                        WHERE organization IS NULL OR organization = '' OR website_url IS NULL OR website_url = '' OR publication_title IS NULL OR publication_title = ''
                    """))

                    # Backfill current_hash from snapshots or monitoring_state
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET current_hash = (
                            SELECT sha256 FROM publication_snapshots 
                            WHERE publication_snapshots.hbs_table_id = hbs_tables.id 
                              AND publication_snapshots.is_current = 1 
                              AND length(publication_snapshots.sha256) = 64 
                            LIMIT 1
                        )
                        WHERE current_hash IS NULL
                    """))
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET current_hash = (
                            SELECT current_sha256 FROM monitoring_state 
                            WHERE monitoring_state.table_id = hbs_tables.id 
                              AND length(monitoring_state.current_sha256) = 64 
                            LIMIT 1
                        )
                        WHERE current_hash IS NULL
                    """))
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET last_data_change_at = COALESCE(
                            (SELECT discovered_at FROM publication_snapshots 
                             WHERE publication_snapshots.hbs_table_id = hbs_tables.id 
                               AND publication_snapshots.is_current = 1 
                             LIMIT 1),
                            last_content_change_detected_at,
                            updated_at
                        )
                        WHERE last_data_change_at IS NULL AND current_hash IS NOT NULL
                    """))

            # 3. Check existing columns of monitoring_history
            if "monitoring_history" in existing_tables:
                hist_cols = {
                    r[1] for r in conn.execute(text("PRAGMA table_info(monitoring_history)")).fetchall()
                }
                new_hist_cols = [
                    ("access_method_used", "VARCHAR(50)"),
                    ("configuration_mode", "VARCHAR(50) DEFAULT 'AUTO'"),
                    ("attempted_methods", "TEXT"),
                    ("hbs_table_id", "INTEGER REFERENCES hbs_tables(id)"),
                    ("publication_period", "VARCHAR(255)"),
                    ("uploaded_date", "VARCHAR(255)"),
                    ("source_published_at", "TIMESTAMP"),
                    ("source_last_updated_at", "TIMESTAMP"),
                    ("source_date_type", "VARCHAR(50)"),
                    ("source_date_confidence", "FLOAT"),
                    ("source_date_evidence", "VARCHAR(500)"),
                    ("change_type", "VARCHAR(50)"),
                    ("change_details", "TEXT"),
                    ("stage_status", "VARCHAR(50)"),
                    ("automated_discovery_status", "VARCHAR(50)"),
                    ("interactive_browser_status", "VARCHAR(50)"),
                ]
                for col_name, col_type in new_hist_cols:
                    if col_name not in hist_cols:
                        try:
                            conn.execute(text(f"ALTER TABLE monitoring_history ADD COLUMN {col_name} {col_type}"))
                            logger.info("Migrated schema: Added column monitoring_history.%s", col_name)
                        except Exception as col_exc:
                            if "duplicate column name" in str(col_exc).lower():
                                logger.debug("Column monitoring_history.%s already exists.", col_name)
                            else:
                                logger.exception("Failed to add column monitoring_history.%s: %s", col_name, col_exc)
                                raise

                # Ensure index on hbs_table_id exists
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_monitoring_history_hbs_table_id ON monitoring_history(hbs_table_id)"))

                if "hbs_tables" in existing_tables:
                    # Safe backfill: If a source_id has exactly 1 linked HBSTable, backfill hbs_table_id
                    conn.execute(text("""
                        UPDATE monitoring_history
                        SET hbs_table_id = (
                            SELECT id FROM hbs_tables WHERE hbs_tables.source_id = monitoring_history.source_id
                        )
                        WHERE hbs_table_id IS NULL
                          AND (SELECT COUNT(*) FROM hbs_tables WHERE hbs_tables.source_id = monitoring_history.source_id) = 1
                    """))

            # 4. Check existing columns of notification_logs
            if "notification_logs" in existing_tables:
                notif_cols = {
                    r[1] for r in conn.execute(text("PRAGMA table_info(notification_logs)")).fetchall()
                }
                if "hbs_table_id" not in notif_cols:
                    try:
                        conn.execute(text("ALTER TABLE notification_logs ADD COLUMN hbs_table_id INTEGER REFERENCES hbs_tables(id)"))
                        logger.info("Migrated schema: Added column notification_logs.hbs_table_id")
                    except Exception as col_exc:
                        if "duplicate column name" in str(col_exc).lower():
                            logger.debug("Column notification_logs.hbs_table_id already exists.")
                        else:
                            logger.exception("Failed to add column notification_logs.hbs_table_id: %s", col_exc)
                            raise

                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_logs_hbs_table_id ON notification_logs(hbs_table_id)"))

                if "hbs_tables" in existing_tables:
                    # Safe backfill: If a source_id has exactly 1 linked HBSTable, backfill hbs_table_id in notification_logs
                    conn.execute(text("""
                        UPDATE notification_logs
                        SET hbs_table_id = (
                            SELECT id FROM hbs_tables WHERE hbs_tables.source_id = notification_logs.source_id
                        )
                        WHERE hbs_table_id IS NULL
                          AND (SELECT COUNT(*) FROM hbs_tables WHERE hbs_tables.source_id = notification_logs.source_id) = 1
                    """))

            # Clean up stale expected_release_month/day for DAILY frequency if columns exist
            if "hbs_tables" in existing_tables:
                hbs_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(hbs_tables)")).fetchall()}
                if "retry_count" not in hbs_cols:
                    conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"))
                if "preferred_language" not in hbs_cols:
                    conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN preferred_language VARCHAR(50) DEFAULT 'English'"))
                if "language_handling" not in hbs_cols:
                    conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN language_handling VARCHAR(50) DEFAULT 'AUTO'"))
                if "is_hidden" not in hbs_cols:
                    conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN is_hidden BOOLEAN NOT NULL DEFAULT 0"))
                if "expected_release_month" in hbs_cols and "frequency" in hbs_cols:
                    conn.execute(text("""
                        UPDATE hbs_tables
                        SET expected_release_month = NULL, expected_release_day = NULL
                        WHERE frequency = 'DAILY' AND (expected_release_month IS NOT NULL OR expected_release_day IS NOT NULL)
                    """))

            # 5. Check existing columns of monitoring_state
            if "monitoring_state" in existing_tables:
                state_cols = {
                    r[1] for r in conn.execute(text("PRAGMA table_info(monitoring_state)")).fetchall()
                }
                for col_name, col_type in [("etag", "VARCHAR(255)"), ("last_modified", "VARCHAR(255)")]:
                    if col_name not in state_cols:
                        try:
                            conn.execute(text(f"ALTER TABLE monitoring_state ADD COLUMN {col_name} {col_type}"))
                            logger.info("Migrated schema: Added column monitoring_state.%s", col_name)
                        except Exception as col_exc:
                            if "duplicate column name" in str(col_exc).lower():
                                logger.debug("Column monitoring_state.%s already exists.", col_name)
                            else:
                                logger.exception("Failed to add column monitoring_state.%s: %s", col_name, col_exc)
                                raise

            if "sources" in existing_tables:
                src_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(sources)")).fetchall()}
                if "preferred_language" not in src_cols:
                    conn.execute(text("ALTER TABLE sources ADD COLUMN preferred_language VARCHAR(50) DEFAULT 'English'"))
                if "language_handling" not in src_cols:
                    conn.execute(text("ALTER TABLE sources ADD COLUMN language_handling VARCHAR(50) DEFAULT 'AUTO'"))
                if "expected_release_month" in src_cols and "frequency" in src_cols:
                    conn.execute(text("""
                        UPDATE sources
                        SET expected_release_month = NULL, expected_release_day = NULL
                        WHERE frequency = 'DAILY' AND (expected_release_month IS NOT NULL OR expected_release_day IS NOT NULL)
                    """))

            # 5. Ensure monitoring_runs and scheduler_state tables exist
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS monitoring_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id VARCHAR(64) NOT NULL UNIQUE,
                    started_at TIMESTAMP NOT NULL,
                    completed_at TIMESTAMP,
                    schedule_type VARCHAR(50) NOT NULL DEFAULT 'DAILY',
                    status VARCHAR(50) NOT NULL DEFAULT 'RUNNING',
                    tables_total INTEGER NOT NULL DEFAULT 0,
                    tables_checked INTEGER NOT NULL DEFAULT 0,
                    tables_updated INTEGER NOT NULL DEFAULT 0,
                    tables_no_new_data INTEGER NOT NULL DEFAULT 0,
                    tables_unavailable INTEGER NOT NULL DEFAULT 0,
                    tables_failed INTEGER NOT NULL DEFAULT 0,
                    emails_sent INTEGER NOT NULL DEFAULT 0,
                    emails_failed INTEGER NOT NULL DEFAULT 0,
                    duration_seconds FLOAT,
                    error_message TEXT,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_monitoring_runs_status ON monitoring_runs(status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_monitoring_runs_started_at ON monitoring_runs(started_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_monitoring_runs_run_id ON monitoring_runs(run_id)"))
            m_run_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(monitoring_runs)")).fetchall()}
            if "results_summary_json" not in m_run_cols:
                conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN results_summary_json TEXT"))
            if "cancel_requested" not in m_run_cols:
                conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN cancel_requested BOOLEAN NOT NULL DEFAULT 0"))
            for col_name, col_def in [
                ("last_heartbeat_at", "DATETIME"),
                ("last_progress_at", "DATETIME"),
                ("current_table_id", "INTEGER"),
                ("current_table_number", "VARCHAR(50)"),
                ("current_stage", "VARCHAR(100)"),
                ("current_operation", "VARCHAR(255)"),
                ("stage_started_at", "DATETIME"),
                ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("stalled_reason", "TEXT"),
            ]:
                if col_name not in m_run_cols:
                    conn.execute(text(f"ALTER TABLE monitoring_runs ADD COLUMN {col_name} {col_def}"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS scheduler_state (
                    id INTEGER PRIMARY KEY,
                    scheduler_enabled BOOLEAN NOT NULL DEFAULT 1,
                    schedule_frequency VARCHAR(50) NOT NULL DEFAULT 'DAILY',
                    schedule_time VARCHAR(20) NOT NULL DEFAULT '04:00',
                    schedule_timezone VARCHAR(50) NOT NULL DEFAULT 'Asia/Kolkata',
                    last_heartbeat_at TIMESTAMP,
                    is_scheduler_running BOOLEAN NOT NULL DEFAULT 0,
                    last_run_started_at TIMESTAMP,
                    last_run_completed_at TIMESTAMP,
                    next_run_at TIMESTAMP,
                    current_run_status VARCHAR(50) NOT NULL DEFAULT 'IDLE',
                    current_run_id VARCHAR(64),
                    current_table_id INTEGER,
                    current_table_number VARCHAR(20),
                    current_table_name VARCHAR(500),
                    current_source VARCHAR(255),
                    current_endpoint VARCHAR(1024),
                    active_checks_count INTEGER NOT NULL DEFAULT 0,
                    active_table_numbers VARCHAR(255),
                    tables_total INTEGER NOT NULL DEFAULT 0,
                    tables_due INTEGER NOT NULL DEFAULT 0,
                    tables_checked INTEGER NOT NULL DEFAULT 0,
                    tables_updated INTEGER NOT NULL DEFAULT 0,
                    tables_no_new_data INTEGER NOT NULL DEFAULT 0,
                    tables_unavailable INTEGER NOT NULL DEFAULT 0,
                    tables_failed INTEGER NOT NULL DEFAULT 0,
                    emails_sent INTEGER NOT NULL DEFAULT 0,
                    emails_failed INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    run_lock_owner VARCHAR(255),
                    run_lock_acquired_at TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL
                )
            """))

            if "scheduler_state" in existing_tables:
                state_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(scheduler_state)")).fetchall()}
                if "active_checks_count" not in state_cols:
                    conn.execute(text("ALTER TABLE scheduler_state ADD COLUMN active_checks_count INTEGER NOT NULL DEFAULT 0"))
                if "active_table_numbers" not in state_cols:
                    conn.execute(text("ALTER TABLE scheduler_state ADD COLUMN active_table_numbers VARCHAR(255)"))

            # 6. Ensure daily_table_executions table exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS daily_table_executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    monitoring_date DATE NOT NULL,
                    execution_key VARCHAR(64) NOT NULL UNIQUE,
                    status VARCHAR(50) NOT NULL DEFAULT 'PENDING',
                    worker_id VARCHAR(128),
                    locked_at TIMESTAMP,
                    lease_expires_at TIMESTAMP,
                    heartbeat_at TIMESTAMP,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    executed_at TIMESTAMP,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_date ON daily_table_executions(monitoring_date)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_key ON daily_table_executions(execution_key)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_table_execution ON daily_table_executions(table_id, monitoring_date)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_status ON daily_table_executions(status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_lease ON daily_table_executions(lease_expires_at)"))

            if "daily_table_executions" in existing_tables:
                dte_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(daily_table_executions)")).fetchall()}
                new_dte_cols = [
                    ("worker_id", "VARCHAR(128)"),
                    ("locked_at", "TIMESTAMP"),
                    ("lease_expires_at", "TIMESTAMP"),
                    ("heartbeat_at", "TIMESTAMP"),
                    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("error_message", "TEXT"),
                ]
                for col_name, col_type in new_dte_cols:
                    if col_name not in dte_cols:
                        conn.execute(text(f"ALTER TABLE daily_table_executions ADD COLUMN {col_name} {col_type}"))


            # 7. Ensure daily_table_schedules table exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS daily_table_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    table_number VARCHAR(20) NOT NULL,
                    monitoring_date DATE NOT NULL,
                    scheduled_time TIMESTAMP NOT NULL,
                    nominal_time TIMESTAMP,
                    jitter_offset_minutes INTEGER,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_schedules_date ON daily_table_schedules(monitoring_date)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_schedules_time ON daily_table_schedules(scheduled_time)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_table_schedule ON daily_table_schedules(table_id, monitoring_date)"))

            # 8. Ensure publication_snapshots table exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS publication_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    publication_label VARCHAR(255),
                    publication_period VARCHAR(50) NOT NULL,
                    publication_month INTEGER,
                    publication_year INTEGER,
                    uploaded_date VARCHAR(100),
                    document_url VARCHAR(2048) NOT NULL,
                    document_type VARCHAR(50) NOT NULL DEFAULT 'PDF',
                    file_size INTEGER,
                    sha256 VARCHAR(64) NOT NULL,
                    discovered_at TIMESTAMP NOT NULL,
                    is_current BOOLEAN NOT NULL DEFAULT 1,
                    acquisition_method VARCHAR(50) DEFAULT 'STATIC_HTTP',
                    source_published_at TIMESTAMP,
                    source_last_updated_at TIMESTAMP,
                    source_date_type VARCHAR(50),
                    source_date_confidence FLOAT,
                    source_date_evidence VARCHAR(500),
                    first_detected_at TIMESTAMP,
                    last_content_change_at TIMESTAMP,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_hbs_table_id ON publication_snapshots(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_period ON publication_snapshots(publication_period)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_sha256 ON publication_snapshots(sha256)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_publication_snapshots_current_unique ON publication_snapshots(hbs_table_id) WHERE is_current = 1"))

            if "publication_snapshots" in existing_tables:
                snap_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(publication_snapshots)")).fetchall()}
                for col_name, col_type in [
                    ("source_published_at", "TIMESTAMP"),
                    ("source_last_updated_at", "TIMESTAMP"),
                    ("source_date_type", "VARCHAR(50)"),
                    ("source_date_confidence", "FLOAT"),
                    ("source_date_evidence", "VARCHAR(500)"),
                    ("first_detected_at", "TIMESTAMP"),
                    ("last_content_change_at", "TIMESTAMP"),
                    ("content_hash", "VARCHAR(64)"),
                ]:
                    if col_name not in snap_cols:
                        conn.execute(text(f"ALTER TABLE publication_snapshots ADD COLUMN {col_name} {col_type}"))

            if "validation_evidence" in existing_tables:
                ve_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(validation_evidence)")).fetchall()}
                if "canonical_content_hash" not in ve_cols:
                    conn.execute(text("ALTER TABLE validation_evidence ADD COLUMN canonical_content_hash VARCHAR(64)"))

            # 9. Ensure publication_artifact_versions table exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS publication_artifact_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    version_number INTEGER NOT NULL DEFAULT 1,
                    sha256 VARCHAR(64) NOT NULL,
                    file_size INTEGER,
                    document_url VARCHAR(2048),
                    content_type VARCHAR(100),
                    storage_path VARCHAR(500),
                    reporting_period VARCHAR(100),
                    source_published_at TIMESTAMP,
                    source_last_updated_at TIMESTAMP,
                    detected_at TIMESTAMP NOT NULL,
                    change_summary TEXT,
                    change_type VARCHAR(50),
                    is_current BOOLEAN NOT NULL DEFAULT 1,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_hbs_table_id ON publication_artifact_versions(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_sha256 ON publication_artifact_versions(sha256)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_detected_at ON publication_artifact_versions(detected_at)"))

            # 10. Ensure workbook_change_records table exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS workbook_change_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    from_artifact_id INTEGER REFERENCES publication_artifact_versions(id) ON DELETE SET NULL,
                    to_artifact_id INTEGER NOT NULL REFERENCES publication_artifact_versions(id) ON DELETE CASCADE,
                    change_type VARCHAR(50) NOT NULL,
                    worksheet_name VARCHAR(255),
                    cell_reference VARCHAR(20),
                    row_context VARCHAR(255),
                    column_context VARCHAR(255),
                    old_value TEXT,
                    new_value TEXT,
                    summary TEXT,
                    detected_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_hbs_table_id ON workbook_change_records(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_change_type ON workbook_change_records(change_type)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_detected_at ON workbook_change_records(detected_at)"))

            # 11. Schema migration marker: set all existing tables and sources to AUTO override
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS schema_migration_markers (
                    marker VARCHAR(100) PRIMARY KEY,
                    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            has_auto_marker = conn.execute(
                text("SELECT 1 FROM schema_migration_markers WHERE marker = 'all_tables_auto_override_v2'")
            ).scalar()
            if not has_auto_marker:
                if "hbs_tables" in existing_tables:
                    conn.execute(text("UPDATE hbs_tables SET publication_type = 'AUTO', access_method = 'AUTO'"))
                if "sources" in existing_tables:
                    conn.execute(text("UPDATE sources SET publication_type = 'AUTO', access_method = 'AUTO'"))
                conn.execute(text("INSERT OR IGNORE INTO schema_migration_markers (marker) VALUES ('all_tables_auto_override_v2')"))
                logger.info("Migrated SQLite schema: updated all existing tables and sources to AUTO acquisition type override (v2).")

            conn.commit()
    except Exception as exc:
        if "duplicate column name" in str(exc).lower():
            logger.debug("SQLite schema migration check notice: %s", exc)
        else:
            logger.exception("SQLite schema migration failed: %s", exc)
            raise


def _migrate_postgres_schema() -> None:
    """Safely ensure missing columns and tables exist in PostgreSQL database."""
    engine = get_engine()
    if str(engine.url).startswith("sqlite"):
        return
    try:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS organization VARCHAR(255)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS website_url VARCHAR(2048)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS publication_title VARCHAR(500)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS current_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS current_content_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE shared_publication_acquisitions ADD COLUMN IF NOT EXISTS current_content_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS last_data_change_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS last_check_status VARCHAR(50) DEFAULT 'NO_NEW_DATA'"))
            conn.execute(text("ALTER TABLE monitoring_state ADD COLUMN IF NOT EXISTS etag VARCHAR(255)"))
            conn.execute(text("ALTER TABLE monitoring_state ADD COLUMN IF NOT EXISTS last_modified VARCHAR(255)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS dashboard_parameters TEXT"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS publication_parameters TEXT"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS preferred_language VARCHAR(50) DEFAULT 'English'"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS language_handling VARCHAR(50) DEFAULT 'AUTO'"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS is_hidden BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE sources ADD COLUMN IF NOT EXISTS preferred_language VARCHAR(50) DEFAULT 'English'"))
            conn.execute(text("ALTER TABLE sources ADD COLUMN IF NOT EXISTS language_handling VARCHAR(50) DEFAULT 'AUTO'"))
            src_pub_col = conn.execute(text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'sources' AND column_name = 'publication_name'"
            )).scalar()
            if src_pub_col and src_pub_col.lower() != "text":
                conn.execute(text("ALTER TABLE sources ALTER COLUMN publication_name TYPE TEXT"))
                logger.info("Migrated PostgreSQL schema: Altered sources.publication_name from %s to TEXT", src_pub_col)
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS publication_period VARCHAR(255)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS uploaded_date VARCHAR(255)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS configuration_mode VARCHAR(50) DEFAULT 'AUTO'"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS attempted_methods TEXT"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS source_published_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS source_last_updated_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS source_date_type VARCHAR(50)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS source_date_confidence FLOAT"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS source_date_evidence VARCHAR(500)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS change_type VARCHAR(50)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS change_details TEXT"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS stage_status VARCHAR(50)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS automated_discovery_status VARCHAR(50)"))
            conn.execute(text("ALTER TABLE monitoring_history ADD COLUMN IF NOT EXISTS interactive_browser_status VARCHAR(50)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS reporting_period VARCHAR(100)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS source_published_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS source_last_updated_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS source_date_type VARCHAR(50)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS source_date_confidence FLOAT"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS source_date_evidence VARCHAR(500)"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS first_detected_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS last_content_change_detected_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE hbs_tables ADD COLUMN IF NOT EXISTS last_successful_download_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS source_published_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS source_last_updated_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS source_date_type VARCHAR(50)"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS source_date_confidence FLOAT"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS source_date_evidence VARCHAR(500)"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS first_detected_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS last_content_change_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE publication_snapshots ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE validation_evidence ADD COLUMN IF NOT EXISTS canonical_content_hash VARCHAR(64)"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS worker_id VARCHAR(128)"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS locked_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0"))
            conn.execute(text("ALTER TABLE daily_table_executions ADD COLUMN IF NOT EXISTS error_message TEXT"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS results_summary_json TEXT"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT false"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS last_heartbeat_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS last_progress_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS current_table_id INTEGER"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS current_table_number VARCHAR(50)"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS current_stage VARCHAR(100)"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS current_operation VARCHAR(255)"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS stage_started_at TIMESTAMP WITH TIME ZONE"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0"))
            conn.execute(text("ALTER TABLE monitoring_runs ADD COLUMN IF NOT EXISTS stalled_reason TEXT"))
            conn.execute(text("ALTER TABLE daily_table_executions ALTER COLUMN executed_at DROP NOT NULL"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_status ON daily_table_executions(status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_daily_table_executions_lease ON daily_table_executions(lease_expires_at)"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS publication_snapshots (
                    id SERIAL PRIMARY KEY,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    publication_label VARCHAR(255),
                    publication_period VARCHAR(50) NOT NULL,
                    publication_month INTEGER,
                    publication_year INTEGER,
                    uploaded_date VARCHAR(100),
                    document_url VARCHAR(2048) NOT NULL,
                    document_type VARCHAR(50) NOT NULL DEFAULT 'PDF',
                    file_size INTEGER,
                    sha256 VARCHAR(64) NOT NULL,
                    discovered_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    is_current BOOLEAN NOT NULL DEFAULT true,
                    acquisition_method VARCHAR(50) DEFAULT 'STATIC_HTTP',
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_hbs_table_id ON publication_snapshots(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_period ON publication_snapshots(publication_period)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_publication_snapshots_sha256 ON publication_snapshots(sha256)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_publication_snapshots_current_unique ON publication_snapshots(hbs_table_id) WHERE is_current = true"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS publication_artifact_versions (
                    id SERIAL PRIMARY KEY,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    version_number INTEGER NOT NULL DEFAULT 1,
                    sha256 VARCHAR(64) NOT NULL,
                    file_size INTEGER,
                    document_url VARCHAR(2048),
                    content_type VARCHAR(100),
                    storage_path VARCHAR(500),
                    reporting_period VARCHAR(100),
                    source_published_at TIMESTAMP WITH TIME ZONE,
                    source_last_updated_at TIMESTAMP WITH TIME ZONE,
                    detected_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    change_summary TEXT,
                    change_type VARCHAR(50),
                    is_current BOOLEAN NOT NULL DEFAULT true,
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_hbs_table_id ON publication_artifact_versions(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_sha256 ON publication_artifact_versions(sha256)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifact_versions_detected_at ON publication_artifact_versions(detected_at)"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS workbook_change_records (
                    id SERIAL PRIMARY KEY,
                    hbs_table_id INTEGER NOT NULL REFERENCES hbs_tables(id) ON DELETE CASCADE,
                    from_artifact_id INTEGER REFERENCES publication_artifact_versions(id) ON DELETE SET NULL,
                    to_artifact_id INTEGER NOT NULL REFERENCES publication_artifact_versions(id) ON DELETE CASCADE,
                    change_type VARCHAR(50) NOT NULL,
                    worksheet_name VARCHAR(255),
                    cell_reference VARCHAR(20),
                    row_context VARCHAR(255),
                    column_context VARCHAR(255),
                    old_value TEXT,
                    new_value TEXT,
                    summary TEXT,
                    detected_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_hbs_table_id ON workbook_change_records(hbs_table_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_change_type ON workbook_change_records(change_type)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_workbook_changes_detected_at ON workbook_change_records(detected_at)"))

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS schema_migration_markers (
                    marker VARCHAR(100) PRIMARY KEY,
                    applied_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                )
            """))
            has_auto_marker = conn.execute(
                text("SELECT 1 FROM schema_migration_markers WHERE marker = 'all_tables_auto_override_v2'")
            ).scalar()
            if not has_auto_marker:
                conn.execute(text("UPDATE hbs_tables SET publication_type = 'AUTO', access_method = 'AUTO'"))
                conn.execute(text("UPDATE sources SET publication_type = 'AUTO', access_method = 'AUTO'"))
                conn.execute(text("INSERT INTO schema_migration_markers (marker) VALUES ('all_tables_auto_override_v2') ON CONFLICT DO NOTHING"))
                logger.info("Migrated PostgreSQL schema: updated all existing tables and sources to AUTO acquisition type override (v2).")

            conn.commit()
            logger.info("Migrated PostgreSQL schema: ensured publication_snapshots, etag, last_modified, and daily_table_executions columns.")
    except Exception as exc:
        logger.debug("PostgreSQL schema migration check notice: %s", exc)


def _migrate_schema() -> None:
    """Run legacy schema sync only for isolated SQLite databases.

    PostgreSQL schemas are managed exclusively by Alembic migrations.
    """
    engine = get_engine()
    if str(engine.url).startswith("sqlite"):
        _migrate_sqlite_schema()


def create_database() -> None:
    """Initialize database schema for SQLite test/local databases.

    For PostgreSQL, use ``apply_migrations()`` or ``alembic upgrade head``
    instead of calling ``metadata.create_all()``.
    """
    engine = get_engine()
    if not str(engine.url).startswith("sqlite"):
        raise RuntimeError(
            "create_database() is restricted to SQLite. "
            "For PostgreSQL, apply explicit Alembic migrations with: alembic upgrade head"
        )
    Base.metadata.create_all(bind=engine)
    _migrate_sqlite_schema(engine)
    logger.info("SQLite database tables created successfully.")


def get_migration_status() -> dict[str, Optional[str] | bool]:
    """Check current Alembic revision vs head revision without modifying the database."""
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    alembic_cfg = Config(str(settings.base_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(settings.base_dir / "alembic"))
    script_dir = ScriptDirectory.from_config(alembic_cfg)
    head_rev = script_dir.get_current_head()

    engine = get_engine()
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        current_rev = context.get_current_revision()

    return {
        "current_revision": current_rev,
        "head_revision": head_rev,
        "is_up_to_date": bool(current_rev is not None and current_rev == head_rev),
    }


def apply_migrations() -> None:
    """Apply authoritative database migrations.

    - PostgreSQL: runs ``alembic upgrade head`` and raises on failure
      (no silent fallback to ``metadata.create_all()``).
    - SQLite: initializes schema via ``create_database()`` for isolated tests.
    """
    engine = get_engine()
    if not str(engine.url).startswith("sqlite"):
        from alembic import command
        from alembic.config import Config

        alembic_cfg = Config(str(settings.base_dir / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(settings.base_dir / "alembic"))
        alembic_cfg.set_main_option("sqlalchemy.url", settings.database_url)
        command.upgrade(alembic_cfg, "head")
        logger.info("Alembic migrations applied successfully to PostgreSQL.")
    else:
        create_database()


def drop_database() -> None:
    """Drop all database tables defined by the declarative models."""
    Base.metadata.drop_all(bind=get_engine())
    logger.warning("Database tables dropped successfully.")


def health_check() -> bool:
    """Verify that the database is reachable.

    Returns:
        bool: ``True`` when a simple SQL query succeeds, otherwise ``False``.
    """
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        logger.info("Database health check passed.")
        return True
    except Exception as exc:  # pragma: no cover - defensive logging path
        logger.exception("Database health check failed: %s", exc)
        return False


@contextmanager
def session_scope() -> Iterator[Session]:
    """Provide a transactional scope around a series of operations."""
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


__all__ = [
    "apply_migrations",
    "create_database",
    "drop_database",
    "get_engine",
    "get_migration_status",
    "get_session",
    "health_check",
    "reset_engine",
    "session_scope",
]


if __name__ == "__main__":
    apply_migrations()
    if health_check():
        print("Database migrations applied and health check passed.")
