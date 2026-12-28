"""Database migration utility: SQLite to PostgreSQL for RBI Source Monitor.

Safely migrates all entities (Sources, HBS tables, Dataset definitions,
Monitoring history, Notification logs, Monitoring runs, Scheduler state)
and establishes the new dedicated minimal monitoring_state table.

Preserves the 15 configured HBS-IS tables, their endpoints, and their baseline hashes.
Supports idempotent re-execution and transaction rollback on failure.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import settings
from database.models import (
    Base,
    HBSTable,
    HBSISDatasetDefinition,
    MonitoringHistory,
    MonitoringRun,
    MonitoringState,
    NotificationLog,
    SchedulerState,
    Source,
)

logger = logging.getLogger("tools.migrate_sqlite_to_postgres")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate RBI Source Monitor database from SQLite to PostgreSQL."
    )
    parser.add_argument(
        "--sqlite-path",
        default=str(PROJECT_ROOT / "database" / "rbi_monitor.db"),
        help="Path to the source SQLite database file.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Target PostgreSQL DATABASE_URL. Defaults to settings.database_url.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate migration steps and display summary without committing changes.",
    )
    return parser.parse_args()


def verify_postgres_connectivity(pg_engine: Engine) -> bool:
    """Verify target PostgreSQL database is reachable and driver is psycopg 3."""
    try:
        with pg_engine.connect() as conn:
            result = conn.execute(text("SELECT version();")).scalar()
            driver_name = pg_engine.dialect.driver
            logger.info("Connected to PostgreSQL successfully. Driver: %s, Version: %s", driver_name, result)
            if "psycopg" not in driver_name.lower():
                logger.warning("Driver '%s' is not psycopg 3. PostgreSQL driver should be psycopg (v3).", driver_name)
        return True
    except Exception as exc:
        logger.error("PostgreSQL connectivity check failed: %s", exc)
        return False


def ensure_postgres_schema(pg_engine: Engine) -> None:
    """Ensure all tables and indexes exist in target PostgreSQL database."""
    logger.info("Ensuring PostgreSQL schema and indexes...")
    try:
        from alembic import command
        from alembic.config import Config
        alembic_ini_path = PROJECT_ROOT / "alembic.ini"
        if alembic_ini_path.exists():
            alembic_cfg = Config(str(alembic_ini_path))
            alembic_cfg.set_main_option("sqlalchemy.url", str(pg_engine.url))
            command.upgrade(alembic_cfg, "head")
            logger.info("Alembic migrations verified and applied to head.")
        else:
            Base.metadata.create_all(bind=pg_engine)
            logger.info("Schema created via Base.metadata.create_all.")
    except Exception as exc:
        logger.warning("Alembic invocation encountered notice: %s. Ensuring tables with metadata.create_all...", exc)
        Base.metadata.create_all(bind=pg_engine)


def reset_postgres_sequences(session: Session) -> None:
    """Reset PostgreSQL serial/identity sequences to max(id) for all tables."""
    sequence_tables = [
        "sources",
        "hbs_tables",
        "hbs_dataset_definitions",
        "monitoring_history",
        "notification_logs",
        "monitoring_runs",
        "monitoring_state",
    ]
    for table_name in sequence_tables:
        try:
            sql = f"""
            SELECT setval(
                pg_get_serial_sequence('{table_name}', 'id'),
                COALESCE((SELECT MAX(id) FROM "{table_name}"), 1),
                (SELECT MAX(id) FROM "{table_name}") IS NOT NULL
            );
            """
            session.execute(text(sql))
        except Exception as exc:
            logger.debug("Sequence reset for %s: %s", table_name, exc)


def parse_timestamp(val: Any) -> Optional[datetime]:
    """Safely parse SQLite ISO-format or datetime string into UTC-aware datetime."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, str):
        val = val.strip()
        try:
            val_clean = val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(val_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(val, fmt)
                    return dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
    return None


def migrate_data(sqlite_path: str, pg_url: str, dry_run: bool = False) -> Dict[str, Any]:
    """Execute complete, transaction-safe, idempotent migration from SQLite to PostgreSQL."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLite database file not found at: {sqlite_path}")

    # Connect to SQLite
    sqlite_conn = sqlite3.connect(sqlite_path)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_cur = sqlite_conn.cursor()

    # Configure PostgreSQL Engine
    pg_engine = create_engine(
        pg_url,
        pool_pre_ping=True,
        echo=False,
    )

    if not verify_postgres_connectivity(pg_engine):
        raise ConnectionError(f"Cannot connect to target PostgreSQL database at {settings.database_url_masked}")

    ensure_postgres_schema(pg_engine)

    SessionLocal = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    session = SessionLocal()

    # Track metrics
    metrics = {
        "sqlite_sources": 0,
        "sqlite_hbs_tables": 0,
        "sqlite_configured_tables": 0,
        "sqlite_history": 0,
        "sqlite_notifications": 0,
        "sqlite_dataset_definitions": 0,
        "sqlite_monitoring_runs": 0,
        "sqlite_scheduler_state": 0,
        "pg_migrated_sources": 0,
        "pg_migrated_tables": 0,
        "pg_migrated_configured_tables": 0,
        "pg_migrated_baselines": 0,
        "pg_migrated_history": 0,
        "pg_migrated_notifications": 0,
        "pg_migrated_dataset_definitions": 0,
        "pg_migrated_runs": 0,
        "pg_migrated_scheduler_state": 0,
        "skipped_existing_rows": 0,
        "failures": 0,
    }

    try:
        session.begin()

        # -------------------------------------------------------------
        # 1. SOURCES
        # -------------------------------------------------------------
        sources_rows = sqlite_cur.execute("SELECT * FROM sources ORDER BY id ASC;").fetchall()
        metrics["sqlite_sources"] = len(sources_rows)
        logger.info("Migrating %d sources from SQLite...", len(sources_rows))

        existing_src_ids = set(session.scalars(select(Source.id)).all())
        for row in sources_rows:
            s_id = row["id"]
            if s_id in existing_src_ids:
                metrics["skipped_existing_rows"] += 1
                continue

            src = Source(
                id=s_id,
                source_name=row["source_name"],
                organization=row["organization"],
                source_url=row["source_url"],
                publication_name=row["publication_name"],
                publication_type=row["publication_type"],
                frequency=row["frequency"],
                expected_release_month=row["expected_release_month"],
                expected_release_day=row["expected_release_day"],
                access_method=row["access_method"] or "AUTO",
                api_url=row["api_url"],
                api_parameters=row["api_parameters"],
                api_status=row["api_status"] or "UNKNOWN",
                api_last_verified_at=parse_timestamp(row["api_last_verified_at"]),
                last_checked_at=parse_timestamp(row["last_checked_at"]),
                next_check_at=parse_timestamp(row["next_check_at"]),
                last_successful_check=parse_timestamp(row["last_successful_check"]),
                last_failed_check=parse_timestamp(row["last_failed_check"]),
                failure_count=int(row["failure_count"] or 0),
                active=bool(row["active"] if row["active"] is not None else True),
                created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
            )
            session.add(src)
            metrics["pg_migrated_sources"] += 1

        session.flush()

        # -------------------------------------------------------------
        # 2. HBS TABLES (Including exact preservation of 15 configured)
        # -------------------------------------------------------------
        hbs_rows = sqlite_cur.execute("SELECT * FROM hbs_tables ORDER BY id ASC;").fetchall()
        metrics["sqlite_hbs_tables"] = len(hbs_rows)
        logger.info("Migrating %d HBS tables from SQLite...", len(hbs_rows))

        existing_tbl_ids = set(session.scalars(select(HBSTable.id)).all())
        for row in hbs_rows:
            t_id = row["id"]
            t_num = row["table_number"]
            is_configured = False
            try:
                num_int = int(t_num)
                if num_int <= 15:
                    is_configured = True
            except ValueError:
                pass
            if is_configured:
                metrics["sqlite_configured_tables"] += 1

            if t_id in existing_tbl_ids:
                metrics["skipped_existing_rows"] += 1
                if is_configured:
                    metrics["pg_migrated_configured_tables"] += 1
                continue

            tbl = HBSTable(
                id=t_id,
                table_number=t_num,
                table_name=row["table_name"],
                chapter_name=row["chapter_name"],
                publication_name=row["publication_name"],
                publication_type=row["publication_type"],
                frequency=row["frequency"],
                expected_release_month=row["expected_release_month"],
                expected_release_day=row["expected_release_day"],
                access_method=row["access_method"] or "AUTO",
                monitoring_endpoint_url=row["monitoring_endpoint_url"],
                publication_target=row["publication_target"],
                publication_section=row["publication_section"],
                publication_variant=row["publication_variant"],
                publication_keywords=row["publication_keywords"],
                publication_exclude_keywords=row["publication_exclude_keywords"],
                api_url=row["api_url"],
                api_parameters=row["api_parameters"],
                api_status=row["api_status"] or "UNKNOWN",
                api_last_verified_at=parse_timestamp(row["api_last_verified_at"]),
                last_checked_at=parse_timestamp(row["last_checked_at"]),
                next_check_at=parse_timestamp(row["next_check_at"]),
                retry_count=int(row["retry_count"] or 0),
                active=bool(row["active"] if row["active"] is not None else True),
                source_id=row["source_id"],
                remarks=row["remarks"],
                created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
            )
            session.add(tbl)
            metrics["pg_migrated_tables"] += 1
            if is_configured:
                metrics["pg_migrated_configured_tables"] += 1

        session.flush()

        # -------------------------------------------------------------
        # 3. DATASET DEFINITIONS
        # -------------------------------------------------------------
        dd_rows = sqlite_cur.execute("SELECT * FROM hbs_dataset_definitions ORDER BY id ASC;").fetchall()
        metrics["sqlite_dataset_definitions"] = len(dd_rows)
        existing_dd_ids = set(session.scalars(select(HBSISDatasetDefinition.id)).all())
        for row in dd_rows:
            d_id = row["id"]
            if d_id in existing_dd_ids:
                metrics["skipped_existing_rows"] += 1
                continue
            dd = HBSISDatasetDefinition(
                id=d_id,
                hbs_is_table_id=row["hbs_is_table_id"],
                dataset_name=row["dataset_name"],
                dataset_identifier=row["dataset_identifier"],
                indicator=row["indicator"],
                fields=row["fields"],
                dimensions=row["dimensions"],
                geography=row["geography"],
                period=row["period"],
                unit=row["unit"],
                extraction_notes=row["extraction_notes"],
                dataset_hash=row["dataset_hash"],
                active=bool(row["active"] if row["active"] is not None else True),
                mapping_status=row["mapping_status"] or "UNMAPPED",
                created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
            )
            session.add(dd)
            metrics["pg_migrated_dataset_definitions"] += 1
        session.flush()

        # -------------------------------------------------------------
        # 4. MONITORING HISTORY
        # -------------------------------------------------------------
        hist_rows = sqlite_cur.execute("SELECT * FROM monitoring_history ORDER BY id ASC;").fetchall()
        metrics["sqlite_history"] = len(hist_rows)
        logger.info("Migrating %d monitoring history rows from SQLite...", len(hist_rows))

        existing_hist_ids = set(session.scalars(select(MonitoringHistory.id)).all())
        hist_batch = []
        for row in hist_rows:
            h_id = row["id"]
            if h_id in existing_hist_ids:
                metrics["skipped_existing_rows"] += 1
                continue

            mh = MonitoringHistory(
                id=h_id,
                hbs_table_id=row["hbs_table_id"],
                source_id=row["source_id"],
                status=row["status"],
                latest_publication_title=row["latest_publication_title"],
                latest_publication_year=row["latest_publication_year"],
                publication_period=row["publication_period"],
                latest_publication_url=row["latest_publication_url"],
                latest_file_name=row["latest_file_name"],
                http_status=row["http_status"],
                etag=row["etag"],
                last_modified=row["last_modified"],
                publication_date=parse_timestamp(row["publication_date"]),
                detected_at=parse_timestamp(row["detected_at"]) or datetime.now(timezone.utc),
                last_checked=parse_timestamp(row["last_checked"]) or datetime.now(timezone.utc),
                access_method_used=row["access_method_used"],
                remarks=row["remarks"],
                response_time_ms=row["response_time_ms"],
                hash_value=row["hash_value"],
                created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
            )
            hist_batch.append(mh)
            metrics["pg_migrated_history"] += 1

            if len(hist_batch) >= 500:
                session.add_all(hist_batch)
                session.flush()
                hist_batch.clear()

        if hist_batch:
            session.add_all(hist_batch)
            session.flush()
            hist_batch.clear()

        # -------------------------------------------------------------
        # 5. NOTIFICATION LOGS
        # -------------------------------------------------------------
        notif_rows = sqlite_cur.execute("SELECT * FROM notification_logs ORDER BY id ASC;").fetchall()
        metrics["sqlite_notifications"] = len(notif_rows)
        logger.info("Migrating %d notification log rows from SQLite...", len(notif_rows))

        existing_notif_ids = set(session.scalars(select(NotificationLog.id)).all())
        notif_batch = []
        for row in notif_rows:
            n_id = row["id"]
            if n_id in existing_notif_ids:
                metrics["skipped_existing_rows"] += 1
                continue

            nl = NotificationLog(
                id=n_id,
                source_id=row["source_id"],
                hbs_table_id=row["hbs_table_id"],
                notification_type=row["notification_type"],
                recipient=row["recipient"],
                subject=row["subject"],
                sent_at=parse_timestamp(row["sent_at"]) or datetime.now(timezone.utc),
                delivery_status=row["delivery_status"] or "PENDING",
                error_message=row["error_message"],
                created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
            )
            notif_batch.append(nl)
            metrics["pg_migrated_notifications"] += 1

            if len(notif_batch) >= 500:
                session.add_all(notif_batch)
                session.flush()
                notif_batch.clear()

        if notif_batch:
            session.add_all(notif_batch)
            session.flush()
            notif_batch.clear()

        # -------------------------------------------------------------
        # 6. MONITORING RUNS
        # -------------------------------------------------------------
        try:
            run_rows = sqlite_cur.execute("SELECT * FROM monitoring_runs ORDER BY id ASC;").fetchall()
            metrics["sqlite_monitoring_runs"] = len(run_rows)
            existing_run_ids = set(session.scalars(select(MonitoringRun.run_id)).all())
            for row in run_rows:
                r_id = row["run_id"]
                if r_id in existing_run_ids:
                    metrics["skipped_existing_rows"] += 1
                    continue
                mr = MonitoringRun(
                    id=row["id"],
                    run_id=r_id,
                    started_at=parse_timestamp(row["started_at"]) or datetime.now(timezone.utc),
                    completed_at=parse_timestamp(row["completed_at"]),
                    schedule_type=row["schedule_type"] or "DAILY",
                    status=row["status"] or "COMPLETED",
                    tables_total=int(row["tables_total"] or 0),
                    tables_checked=int(row["tables_checked"] or 0),
                    tables_updated=int(row["tables_updated"] or 0),
                    tables_no_new_data=int(row["tables_no_new_data"] or 0),
                    tables_unavailable=int(row["tables_unavailable"] or 0),
                    tables_failed=int(row["tables_failed"] or 0),
                    emails_sent=int(row["emails_sent"] or 0),
                    emails_failed=int(row["emails_failed"] or 0),
                    duration_seconds=row["duration_seconds"],
                    error_message=row["error_message"],
                    created_at=parse_timestamp(row["created_at"]) or datetime.now(timezone.utc),
                    updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
                )
                session.add(mr)
                metrics["pg_migrated_runs"] += 1
            session.flush()
        except sqlite3.OperationalError:
            logger.debug("Table monitoring_runs not present in SQLite.")

        # -------------------------------------------------------------
        # 7. SCHEDULER STATE
        # -------------------------------------------------------------
        try:
            sched_rows = sqlite_cur.execute("SELECT * FROM scheduler_state LIMIT 1;").fetchall()
            metrics["sqlite_scheduler_state"] = len(sched_rows)
            if sched_rows:
                row = sched_rows[0]
                existing_state = session.scalar(select(SchedulerState).where(SchedulerState.id == row["id"]))
                if not existing_state:
                    ss = SchedulerState(
                        id=row["id"],
                        scheduler_enabled=bool(row["scheduler_enabled"]),
                        schedule_frequency=row["schedule_frequency"] or "DAILY",
                        schedule_time=row["schedule_time"] or "04:00",
                        schedule_timezone=row["schedule_timezone"] or "Asia/Kolkata",
                        last_heartbeat_at=parse_timestamp(row["last_heartbeat_at"]),
                        is_scheduler_running=bool(row["is_scheduler_running"]),
                        last_run_started_at=parse_timestamp(row["last_run_started_at"]),
                        last_run_completed_at=parse_timestamp(row["last_run_completed_at"]),
                        next_run_at=parse_timestamp(row["next_run_at"]),
                        current_run_status=row["current_run_status"] or "IDLE",
                        current_run_id=row["current_run_id"],
                        current_table_id=row["current_table_id"],
                        current_table_number=row["current_table_number"],
                        current_table_name=row["current_table_name"],
                        current_source=row["current_source"],
                        current_endpoint=row["current_endpoint"],
                        active_checks_count=int(row["active_checks_count"] or 0) if "active_checks_count" in row.keys() else 0,
                        active_table_numbers=row["active_table_numbers"] if "active_table_numbers" in row.keys() else None,
                        tables_total=int(row["tables_total"] or 0),
                        tables_due=int(row["tables_due"] or 0),
                        tables_checked=int(row["tables_checked"] or 0),
                        tables_updated=int(row["tables_updated"] or 0),
                        tables_no_new_data=int(row["tables_no_new_data"] or 0),
                        tables_unavailable=int(row["tables_unavailable"] or 0),
                        tables_failed=int(row["tables_failed"] or 0),
                        emails_sent=int(row["emails_sent"] or 0),
                        emails_failed=int(row["emails_failed"] or 0),
                        last_error=row["last_error"],
                        run_lock_owner=row["run_lock_owner"],
                        run_lock_acquired_at=parse_timestamp(row["run_lock_acquired_at"]),
                        updated_at=parse_timestamp(row["updated_at"]) or datetime.now(timezone.utc),
                    )
                    session.add(ss)
                    metrics["pg_migrated_scheduler_state"] += 1
                else:
                    metrics["skipped_existing_rows"] += 1
            session.flush()
        except sqlite3.OperationalError:
            logger.debug("Table scheduler_state not present in SQLite.")

        # -------------------------------------------------------------
        # 8. CURRENT SHA BASELINE -> MONITORING_STATE TABLE
        # -------------------------------------------------------------
        logger.info("Transferring current SHA baseline to monitoring_state...")

        latest_hashes_query = """
        WITH ranked AS (
            SELECT hbs_table_id, hash_value, last_checked, detected_at,
                   ROW_NUMBER() OVER (PARTITION BY hbs_table_id ORDER BY detected_at DESC, id DESC) as rn
            FROM monitoring_history
            WHERE hbs_table_id IS NOT NULL
              AND hash_value IS NOT NULL
              AND hash_value != ''
              AND hash_value != 'NONE'
        )
        SELECT hbs_table_id, hash_value, last_checked, detected_at
        FROM ranked
        WHERE rn = 1;
        """
        hash_rows = sqlite_cur.execute(latest_hashes_query).fetchall()
        table_hash_map = {
            r["hbs_table_id"]: (r["hash_value"], r["detected_at"] or r["last_checked"])
            for r in hash_rows
        }

        for row in hbs_rows:
            t_id = row["id"]
            t_num = row["table_number"]
            hash_info = table_hash_map.get(t_id)
            curr_sha = hash_info[0] if hash_info else None
            updated_dt = parse_timestamp(hash_info[1]) if hash_info else datetime.now(timezone.utc)

            existing_state = session.scalar(
                select(MonitoringState).where(MonitoringState.table_id == t_id)
            )

            if existing_state is None:
                m_state = MonitoringState(
                    table_id=t_id,
                    table_number=t_num,
                    current_sha256=curr_sha,
                    updated_at=updated_dt or datetime.now(timezone.utc),
                )
                session.add(m_state)
                metrics["pg_migrated_baselines"] += 1
            else:
                if curr_sha and existing_state.current_sha256 != curr_sha:
                    existing_state.current_sha256 = curr_sha
                    existing_state.updated_at = updated_dt or datetime.now(timezone.utc)
                    metrics["pg_migrated_baselines"] += 1
                else:
                    metrics["skipped_existing_rows"] += 1

        session.flush()
        reset_postgres_sequences(session)

        if dry_run:
            session.rollback()
            logger.info("DRY-RUN: Changes successfully rolled back. Database untouched.")
        else:
            session.commit()
            logger.info("TRANSACTION COMMITTED: Migration completed successfully.")

    except Exception as exc:
        session.rollback()
        metrics["failures"] += 1
        logger.exception("Migration failed with error: %s. All changes rolled back.", exc)
        raise
    finally:
        session.close()
        sqlite_conn.close()

    return metrics


def print_migration_summary(metrics: Dict[str, Any]) -> None:
    """Print the exact migration summary requested by the architecture requirements."""
    print("\n==================================================")
    print("RBI SOURCE MONITOR — DATABASE MIGRATION SUMMARY")
    print("==================================================")
    print("Existing SQLite:")
    print(f"    HBS tables: {metrics['sqlite_hbs_tables']}")
    print(f"    Configured HBS tables: {metrics['sqlite_configured_tables']}")
    print(f"    Sources: {metrics['sqlite_sources']}")
    print(f"    Monitoring history: {metrics['sqlite_history']}")
    print(f"    Notification logs: {metrics['sqlite_notifications']}")
    print("\nPostgreSQL:")
    print(f"    migrated tables: {metrics['pg_migrated_tables']}")
    print(f"    migrated configured tables: {metrics['pg_migrated_configured_tables']}")
    print(f"    migrated baselines: {metrics['pg_migrated_baselines']}")
    print(f"    migrated history: {metrics['pg_migrated_history']}")
    print(f"    migrated notifications: {metrics['pg_migrated_notifications']}")
    print(f"    skipped existing rows: {metrics['skipped_existing_rows']}")
    print(f"    failures: {metrics['failures']}")
    print("==================================================\n")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = parse_args()
    sqlite_path = args.sqlite_path
    pg_url = args.database_url or settings.database_url

    logger.info("Starting SQLite -> PostgreSQL Migration...")
    logger.info("Source SQLite: %s", sqlite_path)
    logger.info("Target PostgreSQL: %s", settings.database_url_masked if hasattr(settings, "database_url_masked") else pg_url)

    metrics = migrate_data(sqlite_path, pg_url, dry_run=args.dry_run)
    print_migration_summary(metrics)

    if metrics["failures"] > 0:
        logger.error("Migration failed. Target database not ready.")
        sys.exit(1)
    else:
        logger.info("Migration validated and complete.")


if __name__ == "__main__":
    main()
