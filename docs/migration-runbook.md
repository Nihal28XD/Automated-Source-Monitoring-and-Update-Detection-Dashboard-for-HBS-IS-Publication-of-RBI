# PostgreSQL Migration Runbook (`e6f7a8b9c0d1` -> `f1e21290c469`)

> **Current live state (verified read-only):**
> - Live PostgreSQL revision: `e6f7a8b9c0d1`
> - Repository Alembic head: `f1e21290c469` (`reconcile_orm_schema`, forward-only)
> - Pending revisions from `e6f7a8b9c0d1`: `f7a8b9c0d1e2` (`alter_sources_publication_name_to_text`) -> `f1e21290c469` (`reconcile_orm_schema`)
> - Do **not** run migrations automatically during app startup or use `alembic stamp head`. Execute as a separate explicitly approved maintenance step.

---

## Pre-`c4d8e92f1b0a` Upgrade Restriction

Historical revision `c4d8e92f1b0a` (`set_default_acquisition_type_to_auto`) unconditionally executes:

```sql
UPDATE hbs_tables SET publication_type = 'AUTO', access_method = 'AUTO';
UPDATE sources SET publication_type = 'AUTO', access_method = 'AUTO';
```

All six historical migration files are preserved untouched for auditability. To prevent silent configuration loss on legacy databases, `alembic/env.py` enforces a **fail-closed online pre-upgrade guard**:

- If the database is at `9c1d3cdb7960` or `1eb0d9315a5c`,
- **and** the actual upgrade path crosses `c4d8e92f1b0a`,
- **and** either `sources` or `hbs_tables` contains any non-`AUTO` (non-`NULL`) `publication_type` or `access_method` value,

then `alembic upgrade` **aborts with a `RuntimeError` before executing any migration step**. No DDL runs, the transaction rolls back cleanly, `alembic_version` remains unchanged, and repeated attempts fail identically.

**What upgrades are allowed directly:**
- Fresh empty databases (no rows or only `AUTO` values).
- Databases already at `c4d8e92f1b0a` or later (including `d5e6f7a8b9c0`, `e6f7a8b9c0d1`, and `f7a8b9c0d1e2`).
- Upgrades that stop before `c4d8e92f1b0a` (for example, `9c1d3cdb7960` -> `1eb0d9315a5c`).

**Recovery procedure if the guard blocks an upgrade:**
1. **Do not** run `alembic stamp head`, bypass migration history, or modify historical migration files.
2. **Do not** overwrite or delete existing rows to force the guard to pass.
3. Take and verify a full custom-format `pg_dump` backup (Sections 1-2 below).
4. Export the current revision and all `sources` / `hbs_tables` configuration values (`id`, `source_name`/`table_number`, `publication_type`, `access_method`, URLs, API settings, and hashes) for review:
   ```powershell
   psql -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor -c "
     SELECT version_num FROM alembic_version;
     SELECT id, source_name, publication_type, access_method FROM sources WHERE publication_type <> 'AUTO' OR access_method <> 'AUTO' ORDER BY id;
     SELECT id, table_number, publication_type, access_method FROM hbs_tables WHERE (publication_type IS NOT NULL AND publication_type <> 'AUTO') OR (access_method IS NOT NULL AND access_method <> 'AUTO') ORDER BY id;
   " > "pre_c4d8_config_audit_$timestamp.txt"
   ```
5. Restore the backup into a **disposable** PostgreSQL database to design and verify an explicitly approved maintenance procedure for that legacy database before scheduling any production change.
6. Keep the live database untouched at its current revision until the maintenance procedure is separately reviewed and approved.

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
alembic heads     # Expect: f1e21290c469 (head)
alembic upgrade head
```

---

## 5. Revision Verification

```powershell
alembic current   # Expect: f1e21290c469 (head)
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

### Option A — Schema Downgrade (Not Supported Past `f1e21290c469`)

Revision `f1e21290c469` (`reconcile_orm_schema`) is **forward-only** and its `downgrade()` raises `NotImplementedError`. Use Option B (full backup restore) to roll back.

### Option B — Full Restore from Pre-Migration Backup (recommended if downgrade fails or data corruption occurs)

```powershell
# Stop backend service first
pg_restore --clean --if-exists --no-owner --no-acl -h 127.0.0.1 -p 5432 -U rbi_monitor -d rbi_monitor "backup_rbi_monitor_$timestamp.dump"
alembic current   # Expect: e6f7a8b9c0d1
```

Verify row counts and SHA-256 hashes match `pre_migration_integrity_$timestamp.txt` before restarting the backend.
