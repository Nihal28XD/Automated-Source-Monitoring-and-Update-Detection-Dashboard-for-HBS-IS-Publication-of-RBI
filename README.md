# RBI Source Monitor

Automated monitoring, acquisition, validation, and change-detection platform for **Reserve Bank of India (RBI)** statistical publications and official government data portals (HBS-IS catalog).

---

## Overview

RBI Source Monitor replaces manual checking of dozens of government portals with a reliable, dashboard-driven workflow:

- **React + TypeScript dashboard** for catalog management, onboarding, manual monitoring runs, queue control, per-table cancellation/skip, progress visibility, and artifact change diagnostics.
- **FastAPI REST backend** backed by **PostgreSQL** and **Alembic** migrations.
- **Multi-strategy acquisition pipeline** (official APIs, static HTTP, publication listings, source-specific adapters, headless Playwright, and visible interactive browser fallback).
- **Strict artifact validation & SHA-256 / canonical content hashing** to prevent corrupt, empty, or wrong-edition artifacts from overwriting valid baselines.
- **SMTP-only consolidated email notifications** sending one summary email per monitoring run containing all changed table numbers, backed by a persistent outbox with retry and deduplication.

---

## Technology Stack

| Layer | Technology |
| --- | --- |
| Frontend | React 18, TypeScript 5, Vite 5, Tailwind CSS, TanStack Query, React Hook Form + Zod, Vitest |
| Backend API | Python 3.12, FastAPI, Pydantic v2, Uvicorn |
| Database | PostgreSQL (`psycopg` 3), SQLAlchemy 2, Alembic |
| Acquisition | `requests`, BeautifulSoup4, Playwright (Chromium), source-specific adapters |
| Validation & Diff | `pypdf`, PyMuPDF (`fitz`), `openpyxl`, `pandas`, SHA-256 canonical hashing |
| Notifications | SMTP (`smtplib` with STARTTLS / implicit SSL 465), Gmail App Password compatible |

---

## Architecture Summary

```text
React + TypeScript Frontend (frontend/src/main.tsx)
                │  HTTP / JSON (/api/*)
                ▼
FastAPI Backend (backend/app.py)
 ├── backend/routes/auth.py        (login, logout, session status, signed CSRF)
 ├── backend/routes/system.py      (health, settings, dashboard, sources, scheduler, notifications)
 ├── backend/routes/tables.py      (table CRUD, copy-config, verify-api/target, artifacts)
 ├── backend/routes/monitoring.py  (manual runs, queue add/remove, cancel/skip, history, evidence)
 └── backend/routes/onboarding.py  (URL inspect, validate, manual upload, interactive browser)
                │
                ▼
Service Layer (services/*) + Composition Root (application/__init__.py)
 ├── MonitorService / MonitoringJobManager (first-pass/final-pass, queue, cancellation)
 ├── TwoStageDiscoveryOrchestrator / AcquisitionOrchestrator
 ├── InteractiveBrowserService (headed Playwright fallback)
 ├── ArtifactValidationService / ComparisonService / ExcelDiffService
 ├── DashboardService / OnboardingService / SchedulerStatusService
 └── NotificationService ──► EmailService (SMTP only + NotificationOutbox)
                │
                ▼
PostgreSQL (SQLAlchemy models in database/models.py, migrations in alembic/)
```

For full details, see [docs/architecture.md](docs/architecture.md).

---

## Screenshots

| Dashboard Overview | Monitoring Run Progress |
| --- | --- |
| ![Dashboard Overview](docs/images/dashboard-overview-top.png) | ![Monitoring Run Stage 1](docs/images/monitoring-run-stage1.png) |

---

## Prerequisites

- **Python 3.12**
- **Node.js 20+** and **npm 10+**
- **PostgreSQL 14+** (running and accessible)
- **Playwright Chromium** (installed via `python -m playwright install chromium`)

---

## Quick Start (Local Development)

### 1. Clone & enter canonical repository root

```powershell
cd rbi-source-monitor
```

### 2. Backend Python environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt
python -m playwright install chromium
```

### 3. Environment configuration

Copy the template and fill in your local values (never commit `.env`):

```powershell
Copy-Item .env.example .env
Copy-Item frontend\.env.example frontend\.env
```

Key backend variables in `.env`:

- `DATABASE_URL` — PostgreSQL SQLAlchemy URL (`postgresql+psycopg://USER:PASSWORD@HOST:PORT/DATABASE`)
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USE_TLS`, `SMTP_USERNAME`, `SMTP_PASSWORD` — SMTP credentials (use a 16-character Google App Password for Gmail)
- `NOTIFICATION_RECIPIENT` — comma-separated alert recipient address(es)
- `HEADLESS_BROWSER` — `True` for automated headless runs (interactive browser fallback launches visibly on Windows desktop)
- `AUTH_ENABLED`, `AUTH_USERNAME`, `AUTH_PASSWORD_HASH`, `AUTH_SESSION_SECRET` — API authentication (defaults to `AUTH_ENABLED=true` and fails closed when `APP_ENV=production`)
- `LOG_LEVEL` — `INFO` (or `DEBUG` when diagnosing)

### 4. Database migrations (Alembic)

Normal application startup does **not** alter production tables. Check and apply migrations explicitly:

```powershell
# Check current revision vs head
alembic current
alembic heads

# Apply pending migrations
alembic upgrade head
```

### 5. Start the Backend API

> Only **one backend worker** (`--workers 1`) is supported for the initial deployment because session revocation and login rate-limiting state are held in memory.

```powershell
uvicorn backend.app:app --host 127.0.0.1 --port 8000 --workers 1
```

Or using the backend runner module:

```powershell
python -m backend.main
```

API interactive docs are served at `http://127.0.0.1:8000/docs`.

### 6. Start the Frontend Dashboard

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. Vite proxies `/api` requests to `http://localhost:8000`.

---

## Testing

### Backend (Python)

Live external-source tests are excluded by default via `pyproject.toml` (`-m 'not live'`).

```powershell
pytest tests/test_database_migrations_policy.py `
       tests/test_consolidated_monitoring_and_smtp_email.py `
       tests/test_final_operational_audit.py `
       tests/test_production_readiness_audit.py `
       tests/test_copy_table_dialog_lifecycle.py `
       tests/test_verify_api_endpoint_dry_run.py
```

To explicitly run live tests against external government portals (manual opt-in only):

```powershell
pytest -m live
```

### Frontend (TypeScript + Vitest)

```powershell
cd frontend
npm run build   # Type-checks (tsc) and builds production bundle
npm test        # Runs Vitest component and workflow tests
```

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — system architecture, lifecycle, hashing, notifications, DB schema
- [docs/api.md](docs/api.md) — REST endpoints, schemas, error handling
- [docs/deployment.md](docs/deployment.md) — Windows hosting, PostgreSQL, backups, optional Docker notes
- [docs/migration-runbook.md](docs/migration-runbook.md) — step-by-step live PostgreSQL migration & rollback runbook (`e6f7a8b9c0d1` -> `f7a8b9c0d1e2`)
- [docs/developer-guide.md](docs/developer-guide.md) — folder structure, conventions, adding strategies/adapters/endpoints

---

## Troubleshooting

- **Backend logs warning about Alembic revision mismatch on startup**: Run `alembic current` and `alembic upgrade head` explicitly against your PostgreSQL database.
- **SMTP delivery fails / times out**: Verify `SMTP_HOST`, `SMTP_PORT` (587 STARTTLS or 465 SSL), and App Password. You can test outbound SMTP reachability with `python -m utils.smtp_diagnostics`.
- **Playwright browser missing**: Re-run `python -m playwright install chromium` inside the active virtual environment (or `scripts\install_browser_dependencies.ps1`).
- **Frontend build fails with missing `node_modules`**: Run `npm ci` inside `frontend/`.

---

## License

See [LICENSE](LICENSE).
