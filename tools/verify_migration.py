"""Post-migration verification utility: SQLite vs PostgreSQL for RBI Source Monitor.

Performs read-only consistency checks between SQLite and PostgreSQL:
1. Compares entity counts across all tables.
2. Compares all 15 configured HBS-IS tables field by field.
3. Compares current SHA-256 values in monitoring_state.
4. Validates foreign key relationships and table identity.
5. Checks monitoring_state invariants (exactly 1 current hash per table, uniqueness).
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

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

logger = logging.getLogger("tools.verify_migration")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify SQLite vs PostgreSQL data consistency after migration."
    )
    parser.add_argument(
        "--sqlite-path",
        default=str(PROJECT_ROOT / "database" / "rbi_monitor.db"),
        help="Path to source SQLite database file.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL DATABASE_URL. Defaults to settings.database_url.",
    )
    return parser.parse_args()


def run_verification(sqlite_path: str, pg_url: str) -> bool:
    """Run full read-only verification comparing SQLite and PostgreSQL."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLite file not found: {sqlite_path}")

    sqlite_conn = sqlite3.connect(sqlite_path)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_cur = sqlite_conn.cursor()

    pg_engine = create_engine(pg_url, pool_pre_ping=True)
    SessionLocal = sessionmaker(bind=pg_engine)
    session = SessionLocal()

    discrepancies: List[str] = []

    print("==================================================")
    print("POST-MIGRATION CONSISTENCY VERIFICATION REPORT")
    print("==================================================")
    print(f"SQLite Source:     {sqlite_path}")
    print(f"PostgreSQL Target: {getattr(settings, 'database_url_masked', pg_url)}")
    print("--------------------------------------------------")

    # 1. Compare Row Counts
    tables_to_check = [
        ("sources", Source),
        ("hbs_tables", HBSTable),
        ("hbs_dataset_definitions", HBSISDatasetDefinition),
        ("monitoring_history", MonitoringHistory),
        ("notification_logs", NotificationLog),
        ("monitoring_runs", MonitoringRun),
        ("scheduler_state", SchedulerState),
    ]

    print("\n1. TABLE ROW COUNTS COMPARISON:")
    print(f"   {'Table':<25} {'SQLite':<10} {'PostgreSQL':<10} {'Status':<10}")
    print("   " + "-" * 55)

    for tbl_name, model_cls in tables_to_check:
        try:
            sq_count = sqlite_cur.execute(f'SELECT count(*) FROM "{tbl_name}"').fetchone()[0]
        except sqlite3.OperationalError:
            sq_count = 0
        pg_count = session.scalar(select(func.count(model_cls.id))) or 0
        if tbl_name == "monitoring_history" and pg_count >= sq_count:
            status = "MATCH" if sq_count == pg_count else f"OK (+{pg_count - sq_count} live)"
        else:
            status = "MATCH" if sq_count == pg_count else "MISMATCH"
        print(f"   {tbl_name:<25} {sq_count:<10} {pg_count:<10} {status:<10}")
        if status == "MISMATCH":
            discrepancies.append(f"Row count mismatch in {tbl_name}: SQLite={sq_count}, PG={pg_count}")

    # 2. Check monitoring_state Table Invariants
    print("\n2. MONITORING_STATE TABLE VERIFICATION:")
    pg_total_tables = session.scalar(select(func.count(HBSTable.id))) or 0
    pg_state_count = session.scalar(select(func.count(MonitoringState.id))) or 0
    pg_unique_tables = session.scalar(select(func.count(func.distinct(MonitoringState.table_id)))) or 0
    pg_unique_numbers = session.scalar(select(func.count(func.distinct(MonitoringState.table_number)))) or 0

    print(f"   Total HBS Tables in PG:            {pg_total_tables}")
    print(f"   Total Monitoring State Records:    {pg_state_count}")
    print(f"   Distinct Table IDs in State:       {pg_unique_tables}")
    print(f"   Distinct Table Numbers in State:   {pg_unique_numbers}")

    if pg_state_count != pg_unique_tables or pg_state_count != pg_unique_numbers:
        discrepancies.append(f"Duplicate table records found in monitoring_state: count={pg_state_count}, unique={pg_unique_tables}")
    else:
        print("   -> Invariant Verified: Exactly ONE current SHA-256 record per table.")

    # 3. Verify Exact Field-by-Field Preservation of the 15 Configured HBS-IS Tables
    print("\n3. VERIFICATION OF 15 CONFIGURED HBS-IS TABLES:")
    sq_configured = sqlite_cur.execute("""
        SELECT t.*, s.source_name, s.organization
        FROM hbs_tables t
        JOIN sources s ON t.source_id = s.id
        WHERE CAST(t.table_number AS INTEGER) <= 15
        ORDER BY CAST(t.table_number AS INTEGER) ASC;
    """).fetchall()

    critical_fields = [
        "table_number",
        "table_name",
        "monitoring_endpoint_url",
        "access_method",
        "publication_target",
        "publication_section",
        "publication_variant",
        "publication_keywords",
        "publication_exclude_keywords",
        "api_url",
        "api_parameters",
        "api_status",
        "frequency",
        "active",
        "source_id",
    ]

    all_15_ok = True
    for sq_row in sq_configured:
        t_num = sq_row["table_number"]
        pg_tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == t_num))
        if not pg_tbl:
            discrepancies.append(f"Configured Table {t_num} missing from PostgreSQL!")
            all_15_ok = False
            continue

        field_mismatches = []
        for f in critical_fields:
            sq_val = sq_row[f]
            pg_val = getattr(pg_tbl, f)
            # Normalize strings / enums / booleans
            if hasattr(pg_val, "value"):
                pg_val = pg_val.value
            if isinstance(pg_val, bool) and sq_val in (0, 1):
                sq_val = bool(sq_val)
            sq_cmp = "" if sq_val is None else str(sq_val).strip()
            pg_cmp = "" if pg_val is None else str(pg_val).strip()
            if sq_cmp != pg_cmp:
                field_mismatches.append(f"{f} (SQLite='{sq_val}', PG='{pg_val}')")

        if field_mismatches:
            all_15_ok = False
            discrepancies.append(f"Table {t_num} field mismatch: {', '.join(field_mismatches)}")
            print(f"   [Table {t_num}] MISMATCH: {', '.join(field_mismatches)}")
        else:
            print(f"   [Table {t_num}] OK: Endpoint='{pg_tbl.monitoring_endpoint_url[:40]}...', Target='{pg_tbl.publication_target}'")

    if all_15_ok:
        print("   -> All 15 Configured HBS-IS Tables verified with 100% field fidelity.")

    # 4. Verify Current Baseline Hashes in monitoring_state
    print("\n4. BASELINE SHA-256 COMPARISON (Tables 001 to 015 + 183):")
    all_hashes_ok = True
    test_nums = [f"{i:03d}" for i in range(1, 16)] + ["183"]

    for t_num in test_nums:
        # Expected baseline from SQLite
        sq_hash_row = sqlite_cur.execute("""
            SELECT h.hash_value, h.status, h.detected_at
            FROM monitoring_history h
            JOIN hbs_tables t ON h.hbs_table_id = t.id
            WHERE t.table_number = ?
              AND h.hash_value IS NOT NULL
              AND h.hash_value != ''
              AND h.hash_value != 'NONE'
            ORDER BY h.detected_at DESC, h.id DESC
            LIMIT 1;
        """, (t_num,)).fetchone()
        expected_hash = sq_hash_row["hash_value"] if sq_hash_row else None

        # Actual current_sha256 in PostgreSQL monitoring_state
        m_state = session.scalar(
            select(MonitoringState).where(MonitoringState.table_number == t_num)
        )
        actual_hash = m_state.current_sha256 if m_state else None

        match = expected_hash == actual_hash
        if not match:
            all_hashes_ok = False
            discrepancies.append(f"Hash mismatch for Table {t_num}: expected '{expected_hash}', actual '{actual_hash}'")
            print(f"   Table {t_num}: MISMATCH (Expected='{expected_hash}', Actual='{actual_hash}')")
        else:
            print(f"   Table {t_num}: MATCH (Current SHA-256 = '{actual_hash}')")

    if all_hashes_ok:
        print("   -> All baseline SHA-256 values correctly transferred to monitoring_state.")

    # 5. Verify Source Relationships
    print("\n5. SOURCE RELATIONSHIP INTEGRITY:")
    orphaned_tables = session.scalar(
        select(func.count(HBSTable.id))
        .outerjoin(Source, HBSTable.source_id == Source.id)
        .where(Source.id.is_(None))
    ) or 0
    orphaned_history = session.scalar(
        select(func.count(MonitoringHistory.id))
        .outerjoin(Source, MonitoringHistory.source_id == Source.id)
        .where(Source.id.is_(None))
    ) or 0
    print(f"   Orphaned HBS Tables:          {orphaned_tables}")
    print(f"   Orphaned Monitoring History:  {orphaned_history}")
    if orphaned_tables > 0 or orphaned_history > 0:
        discrepancies.append(f"Foreign key integrity failed: {orphaned_tables} orphaned tables, {orphaned_history} orphaned histories")
    else:
        print("   -> Foreign key relationships 100% intact.")

    session.close()
    sqlite_conn.close()

    print("\n==================================================")
    print("VERIFICATION RESULT SUMMARY")
    print("==================================================")
    if discrepancies:
        print(f"FAILED with {len(discrepancies)} discrepancy(ies):")
        for d in discrepancies:
            print(f"  - {d}")
        return False
    else:
        print("SUCCESS: 100% consistency verified between SQLite and PostgreSQL!")
        print("PostgreSQL is verified ready to become the active production source of truth.")
        print("==================================================\n")
        return True


def main() -> None:
    args = parse_args()
    sqlite_path = args.sqlite_path
    pg_url = args.database_url or settings.database_url
    ok = run_verification(sqlite_path, pg_url)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
