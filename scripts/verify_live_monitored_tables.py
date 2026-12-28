"""Live PostgreSQL verification script for monitored tables.

Tests live execution and persistence for:
- Table 008 (Census - Rural Unemployment)
- Table 009 (Census - Urban Unemployment)
- Table 005 (Census - Maternal Mortality Ratio)
- Table 053 (MOSPI - Gross Sown Area)
- Table 001 (Ministry of Education - API)

Verifies:
- Final backend execution result
- Database persistence (last_check_status, current_hash, last_checked_at)
- Dashboard API response consistency
"""

import sys
import os

sys.path.insert(0, "rbi-source-monitor")

from database.database import get_session
from database.models import HBSTable, Source
from services.monitor_service import MonitorService
from services.comparison_service import ComparisonService
from services.notification_service import NotificationService
from services.dashboard_service import DashboardService
from utils.helpers import is_valid_sha256

def verify_table(table_number: str):
    print(f"\n=======================================================")
    print(f"VERIFYING TABLE {table_number}")
    print(f"=======================================================")
    session = get_session()
    try:
        table = session.query(HBSTable).filter_by(table_number=table_number).first()
        if not table:
            print(f"Table {table_number} not found in database!")
            return None

        source = table.source
        print(f"Name: {table.table_name}")
        print(f"Organization: {table.organization}")
        print(f"Configured Access Method: {table.access_method}")
        print(f"Initial DB Status: {table.last_check_status}")
        print(f"Initial DB Hash: {table.current_hash}")

        # Run backend check via MonitorService
        monitor_svc = MonitorService(session, ComparisonService(), NotificationService())
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        session.commit()
        session.refresh(table)

        print(f"\n--- Backend Execution Result ---")
        print(f"Comparison Result Status: {getattr(res.comparison_result, 'status', None)}")
        print(f"Access Method Used: {res.access_method_used}")
        print(f"Error Summary: {res.error_message}")
        print(f"Latency: {getattr(res, 'response_time_ms', None) or (getattr(res.monitoring_history, 'response_time_ms', None) if getattr(res, 'monitoring_history', None) else 0)} ms")

        print(f"\n--- Database Post-Check State ---")
        print(f"DB last_check_status: {table.last_check_status}")
        print(f"DB current_hash: {table.current_hash}")
        print(f"DB last_checked_at: {table.last_checked_at}")
        print(f"Is Valid SHA-256: {is_valid_sha256(table.current_hash)}")

        # Verify Dashboard API response consistency
        all_tables = DashboardService.get_all_tables(session)
        dash_table = next((t for t in all_tables if t["table_number"] == table_number), None)
        print(f"\n--- Dashboard Service Representation ---")
        print(f"Dashboard Status: {dash_table.get('status') if dash_table else 'NOT FOUND'}")
        print(f"Dashboard Hash: {dash_table.get('current_hash') if dash_table else 'NOT FOUND'}")
        print(f"Dashboard Last Checked: {dash_table.get('last_checked') if dash_table else 'NOT FOUND'}")

        return {
            "table_number": table_number,
            "name": table.table_name,
            "org": table.organization,
            "method": res.access_method_used,
            "comp_status": str(getattr(res.comparison_result, 'status', None)),
            "db_status": table.last_check_status,
            "db_hash": table.current_hash,
            "dash_status": dash_table.get("status") if dash_table else None,
            "dash_hash": dash_table.get("current_hash") if dash_table else None,
        }
    finally:
        session.close()

if __name__ == "__main__":
    targets = ["008", "009", "005", "053", "001"]
    results = []
    for t in targets:
        try:
            r = verify_table(t)
            if r:
                results.append(r)
        except Exception as e:
            print(f"Exception verifying table {t}: {e}")
            import traceback
            traceback.print_exc()

    print("\n=======================================================")
    print("LIVE VERIFICATION SUMMARY TABLE")
    print("=======================================================")
    print(f"{'Table':<7} | {'Org':<25} | {'Acq Method':<12} | {'DB Status':<18} | {'DB Hash (first 12)':<18} | {'Dash Status':<18}")
    print("-" * 105)
    for r in results:
        h = (r['db_hash'][:12] + '...') if r['db_hash'] else 'None'
        print(f"{r['table_number']:<7} | {r['org'][:25]:<25} | {str(r['method']):<12} | {str(r['db_status']):<18} | {h:<18} | {str(r['dash_status']):<18}")
