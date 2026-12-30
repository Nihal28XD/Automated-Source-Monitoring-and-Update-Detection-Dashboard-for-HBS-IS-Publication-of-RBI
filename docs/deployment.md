# Deployment Guide

The primary supported deployment target is **local Windows hosting** with PostgreSQL and a desktop session (required for visible interactive browser fallback). Docker is provided as an optional **headless-only** backend build.

> **Release status note:** This repository is a release-candidate checkpoint — not yet certified production-ready. Review [docs/release-audit/failure-classification.md](release-audit/failure-classification.md) for current validation limits, remaining legacy offline test failures, and known issues before production deployment.

---

## 1. Prerequisites (Windows)

- Windows 10/11 or Windows Server with desktop session (for interactive browser fallback)
- Python 3.12
- Node.js 20+ (to build the frontend bundle)
- PostgreSQL 14+ running as a Windows service
- Outbound HTTPS (443) to monitored portals and outbound SMTP (587 or 465) to your mail server

---

## 2. PostgreSQL Setup

Create a dedicated database and role:

```sql
CREATE USER rbi_monitor WITH PASSWORD '<strong-password>';
CREATE DATABASE rbi_monitor OWNER rbi_monitor;
```

Set `DATABASE_URL` in `.env`:

```ini
DATABASE_URL=postgresql+psycopg://rbi_monitor:<password>@127.0.0.1:5432/rbi_monitor
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=20
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE=1800
```

---

## 3. Environment Configuration

Copy `.env.example` to `.env` (and `frontend/.env.example` to `frontend/.env`). Never commit `.env` files.

```ini
APP_ENV=production
AUTH_ENABLED=true
AUTH_USERNAME=admin
# Generate with: python -m backend.auth --hash-password
AUTH_PASSWORD_HASH=scrypt$<salt>$<hash>
# Minimum 32 random characters required in production (fails closed if missing/short)
AUTH_SESSION_SECRET=<32+-char-random-secret>
AUTH_SESSION_TTL_SECONDS=28800
AUTH_LOGIN_MAX_ATTEMPTS=10
AUTH_LOGIN_USER_MAX_ATTEMPTS=30
AUTH_LOGIN_WINDOW_SECONDS=300
# Only trust X-Forwarded-For from explicit reverse-proxy IPs/CIDRs
TRUSTED_PROXY_IPS=
# Optional strict Host allowlist (comma-separated hostnames)
ALLOWED_HOSTS=
LOG_LEVEL=INFO
HEADLESS_BROWSER=True
CORS_ALLOWED_ORIGINS=https://your-monitor-host.example.com

# SMTP (required for consolidated alert emails)
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USE_TLS=True
SMTP_USERNAME=<sender-email>
SMTP_PASSWORD=<app-password>
NOTIFICATION_RECIPIENT=<recipient-email>
```

> **Fail-closed behavior:** When `APP_ENV=production`, startup aborts if `AUTH_SESSION_SECRET` is missing or shorter than 32 characters, if plaintext `AUTH_PASSWORD` is used instead of `AUTH_PASSWORD_HASH`, or if no valid user accounts are configured.
>
> **SMTP note:** For Gmail accounts with 2-Step Verification, generate a 16-character Google App Password for `SMTP_PASSWORD`. OAuth and HTTPS email providers are not used.

---

## 4. Browser Dependencies

Install Playwright Chromium inside the backend virtual environment:

```powershell
.\.venv\Scripts\Activate.ps1
python -m playwright install chromium
```

Or run the helper script:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_browser_dependencies.ps1
```

---

## 5. Database Migrations (Alembic)

The application does **not** run automatic DDL or silently call `metadata.create_all()` on PostgreSQL. On startup, it only logs a read-only warning if the database revision differs from Alembic head (`f1e21290c469`).

### 5A. Fresh Local Database Setup (Empty Database Only)

For a brand-new, empty local database with no existing data:

```powershell
alembic heads          # Confirm expected head revision
alembic upgrade head   # Create schema from initial migration to head
alembic current        # Verify database is at head
```

### 5B. Upgrading an Existing or Live Database (Backup & Explicit Approval Required)

**Never** run `alembic upgrade head` against an existing or live database without taking a verified backup, testing the upgrade on a disposable restored copy, and receiving explicit approval.

Follow the complete procedure in [docs/migration-runbook.md](migration-runbook.md):

1. Stop the backend service so no active monitoring run writes to the database.
2. Take a custom-format backup with `pg_dump -Fc` and record pre-migration row counts and SHA-256 baseline hashes.
3. Verify backup archive readability with `pg_restore --list`.
4. Restore into a **temporary disposable database** and dry-run `alembic upgrade head`.
5. After explicit approval, apply `alembic upgrade head` to the live database.
6. Verify the Alembic revision, column types, row counts, and SHA-256 hashes match the pre-migration snapshot.

> **Current live checkpoint:** Existing live PostgreSQL database remains at revision `f7a8b9c0d1e2` while repository Alembic head is `f1e21290c469` (`reconcile_orm_schema`, forward-only). The only pending migration is `f1e21290c469`; the live database upgrade has **not** been applied and remains pending separate approval.

---

## 6. Start Backend & Frontend

### Backend

> **Single-Worker Requirement (Initial Deployment):** Token revocation (`_REVOKED_JTIS`) and login rate-limiting buckets are stored in process memory inside `backend/auth.py`. For the initial deployment, run **exactly one** backend worker (`--workers 1`).
>
> **Requirements for Future Multi-Worker Deployment:**
> 1. Move JTI revocation storage (`_REVOKED_JTIS`) to a shared store (e.g., PostgreSQL table or Redis with TTL expiry) so logout on one worker revokes sessions across all workers.
> 2. Move login rate-limiting counters (`LoginRateLimiter`) to the same shared store so attackers cannot multiply attempt budgets across workers.
> 3. Keep `AUTH_SESSION_SECRET` identical across every worker via environment injection.
> 4. Keep PostgreSQL-backed monitoring run locking enabled (already database-backed) so only one worker executes a monitoring run at a time.
> 5. Note that visible interactive browser fallback sessions (`InteractiveBrowserManager`) are process-local desktop GUI sessions; multi-worker deployments must route `/api/onboarding/interactive-browser/{session_id}/*` with sticky sessions or dedicate a single worker.

```powershell
.\.venv\Scripts\Activate.ps1
uvicorn backend.app:app --host 127.0.0.1 --port 8000 --workers 1
```

(Or `python -m backend.main`.)

### Monitoring Execution Mode

There is **no automatic monitoring scheduler**. Monitoring starts only via an explicit dashboard action or documented API request (`POST /api/monitoring/run` or `POST /api/tables/{table_number}/check`).

### Frontend

Build static assets:

```powershell
cd frontend
npm ci
npm run build
```

Serve `frontend/dist/` with a static server / reverse proxy (IIS, Nginx, Caddy) forwarding `/api/*` to `http://127.0.0.1:8000`. For local single-user operation, `npm run dev` on port `5173` proxies `/api/*` automatically.

---

## 7. Headless vs Interactive Browser Mode

| Mode | Environment | Behavior |
| --- | --- | --- |
| **Headless** (`HEADLESS_BROWSER=True`) | Windows, Linux, Docker | Automated Playwright discovery runs without opening a GUI window. |
| **Visible Interactive Fallback** | **Windows desktop session only** | Launched on demand from the dashboard when automated discovery fails or requires user interaction. **Not supported inside headless Docker containers.** |

---

## 8. Backup & Recovery

Take a PostgreSQL backup before every upgrade or migration:

```powershell
pg_dump -Fc --no-owner --no-acl -h 127.0.0.1 -U rbi_monitor rbi_monitor -f backup_rbi_monitor_YYYYMMDD.dump
```

Verify archive readability:

```powershell
pg_restore --list backup_rbi_monitor_YYYYMMDD.dump
```

Restore if needed:

```powershell
pg_restore --clean --if-exists --no-owner --no-acl -h 127.0.0.1 -U rbi_monitor -d rbi_monitor backup_rbi_monitor_YYYYMMDD.dump
```

Also back up runtime artifact files under `data/artifacts/` separately from the Git repository.

---

## 9. Updating an Existing Deployment

1. Follow [docs/migration-runbook.md](migration-runbook.md): back up PostgreSQL (`pg_dump`) and verify archive readability.
2. Pull the latest code.
3. Update Python deps: `pip install -r requirements.txt`.
4. Check pending migrations (`alembic current`, `alembic heads`), dry-run on a disposable restored DB, and apply `alembic upgrade head` only with approval.
5. Rebuild frontend: `cd frontend && npm ci && npm run build`.
6. Restart the single-worker backend (`--workers 1`) and verify `GET /api/health`.

---

## 10. Optional Docker Build (Headless Backend Only)

> **Verification status:** The Docker image build was **not** executed during the latest release-candidate audit because `com.docker.service` was stopped in the non-elevated Windows environment. Docker is optional for local Windows hosting.

```powershell
docker build -t rbi-source-monitor-api .
docker run --env-file .env -p 8000:8000 rbi-source-monitor-api
```

`.dockerignore` prevents `.env`, local databases, logs, artifacts, virtual environments, `node_modules`, and certificate caches from entering the image. Apply PostgreSQL migrations explicitly before running the container against an existing database.
