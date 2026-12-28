# PostgreSQL Migration Runbook (`e6f7a8b9c0d1` -> `f7a8b9c0d1e2`)

> **Current live state (verified read-only):**
> - Live PostgreSQL revision: `e6f7a8b9c0d1`
> - Repository Alembic head: `f7a8b9c0d1e2` (`alter_sources_publication_name_to_text`)
> - Change: Alters `sources.publication_name` from `VARCHAR(255)` to `TEXT` (idempotent check via `information_schema.columns`).
> - Do **not** run this migration automatically during app startup or stamp the database. Execute as a separate explicitly approved maintenance step.

---

## 1. Pre-Migration Backup

Stop the backend service first (ensure zero active monitoring runs), then take a custom-format PostgreSQL dump:

```powershell
$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
pg_dump -Fc --no-owner --no-acl -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -f "backup_rbi_monitor_$timestamp.dump"
```

Record row counts and SHA-256 baseline snapshot checksums before migrating:

```powershell
psql -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -c "
  SELECT 'sources' AS tbl, COUNT(*) FROM sources
  UNION ALL SELECT 'hbs_tables', COUNT(*) FROM hbs_tables
  UNION ALL SELECT 'monitoring_history', COUNT(*) FROM monitoring_history
  UNION ALL SELECT 'monitoring_runs', COUNT(*) FROM monitoring_runs;
  SELECT table_number, current_hash FROM hbs_tables WHERE current_hash IS NOT NULL ORDER BY table_number;
" > "pre_migration_integrity_$timestamp.txt"
```

---

## 2. Backup Verification

Verify archive readability and table-of-contents integrity:

```powershell
pg_restore --list "backup_rbi_monitor_$timestamp.dump" | Select-Object -First 40
if ($LASTEXITCODE -ne 0) { throw "Backup archive verification failed!" }
```

---

## 3. Disposable Restore Verification

Restore the backup into a **temporary disposable database** and dry-test the migration before touching the live database:

```powershell
createdb -h 127.0.0.1 -p 5432 -U rbi_monitor rbi_monitor_mig_test
pg_restore --no-owner --no-acl -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor_mig_test "backup_rbi_monitor_$timestamp.dump"

# Run upgrade against disposable DB
$env:DATABASE_URL = "postgresql+psycopg://rbi_monitor:<PASSWORD>@127.0.0.1:5432/rbi_monitor_mig_test"
alembic current
alembic upgrade head
alembic current

# Clean up disposable DB after verifying counts/hashes
Remove-Item Env:DATABASE_URL
dropdb -h 127.0.0.1 -p 5432 -U rbi_monitor rbi_monitor_mig_test
```

---

## 4. Apply Live Migration (Explicit Approval Required)

```powershell
# Confirm .env points to the target live PostgreSQL DB
alembic current   # Expect: e6f7a8b9c0d1
alembic heads     # Expect: f7a8b9c0d1e2 (head)
alembic upgrade head
```

---

## 5. Revision Verification

```powershell
alembic current   # Expect: f7a8b9c0d1e2 (head)
python -c "from database.database import get_migration_status; s = get_migration_status(); print(s); assert s['is_up_to_date']"
```

Verify column type in PostgreSQL:

```powershell
psql -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -c "
  SELECT column_name, data_type, is_nullable
  FROM information_schema.columns
  WHERE table_schema = current_schema()
    AND table_name = 'sources'
    AND column_name = 'publication_name';
"
# Expect: publication_name | text | NO
```

---

## 6. Post-Migration Record & Hash Integrity Checks

```powershell
psql -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -c "
  SELECT 'sources' AS tbl, COUNT(*) FROM sources
  UNION ALL SELECT 'hbs_tables', COUNT(*) FROM hbs_tables
  UNION ALL SELECT 'monitoring_history', COUNT(*) FROM monitoring_history
  UNION ALL SELECT 'monitoring_runs', COUNT(*) FROM monitoring_runs;
  SELECT table_number, current_hash FROM hbs_tables WHERE current_hash IS NOT NULL ORDER BY table_number;
" > "post_migration_integrity_$timestamp.txt"

Compare-Object (Get-Content "pre_migration_integrity_$timestamp.txt") (Get-Content "post_migration_integrity_$timestamp.txt")
# Expect: zero differences
```

Start the single-worker backend (`uvicorn backend.app:app --host 127.0.0.1 --port 8000 --workers 1`) and verify `GET /api/health` returns `"status": "healthy"`.

---

## 7. Rollback & Recovery Procedure

### Option A — Schema Downgrade (safe only if no row exceeds 255 characters)

```powershell
psql -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -c "SELECT MAX(LENGTH(publication_name)) FROM sources;"
# Only proceed if max length <= 255:
alembic downgrade e6f7a8b9c0d1
alembic current   # Expect: e6f7a8b9c0d1
```

### Option B — Full Restore from Pre-Migration Backup (recommended if downgrade fails or data corruption occurs)

```powershell
# Stop backend service first
pg_restore --clean --if-exists --no-owner --no-acl -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor "backup_rbi_monitor_$timestamp.dump"
alembic current   # Expect: e6f7a8b9c0d1
```

Verify row counts and SHA-256 hashes match `pre_migration_integrity_$timestamp.txt` before restarting the backend.
