# RBI Source Monitor

**Manual, dashboard-driven monitoring, acquisition, validation, and change-detection platform** for Reserve Bank of India (RBI) statistical publications and official Indian government data portals (HBS-IS catalog).

> **Project status:** **Release-Candidate Checkpoint** (not yet claimed production-ready). Core authentication, frontend login flow, strict artifact validation, single-current-hash baseline tracking, publication qualifier matching, async browser cleanup, and backup/restore migration runbook are verified. See [Project Status & Known Limitations](#project-status--known-limitations) before deploying.

---

## Key Features

- **On-demand dashboard monitoring (no automatic scheduler)** — Runs start strictly from an explicit dashboard action or API call (`POST /api/monitoring/run` or `POST /api/tables/{table_number}/check`). Supports selective/all table runs, first-pass/final-pass execution, live progress polling, dynamic queue add/remove, run cancellation, per-table skip, and DB-backed locking to prevent duplicate workers.
- **Session authentication & CSRF protection** — Built-in `scrypt` password hashing, HMAC-SHA256 signed session tokens (`HttpOnly`, `SameSite=Lax` cookies or `Authorization: Bearer`), session-bound signed CSRF tokens, `Origin`/`Host` validation, proxy-aware login rate limiting, logout token revocation, and fail-closed production startup checks. No passwords or tokens are stored in `localStorage` or `sessionStorage`.
- **Multi-strategy acquisition pipeline** — Official/public APIs, direct HTTP, HTML/listing pages, sitemaps/RSS, source-specific adapters (`cea`, `census`, `dfpd`, `morth`, `mospi`, `pmgsy`, `report_viewer`, `sdg`, `udise`, `upag`), headless Playwright, and visible desktop interactive browser fallback.
- **Strict validation & single-current-hash baseline** — `ArtifactValidationService.verify_acquisition_integrity()` blocks zero-byte, corrupt, HTML error/landing, and wrong-series artifacts from replacing valid baselines. `PublicationFamilyMatcher` enforces mutually exclusive statistical qualifier conflict checks (e.g., `gross` vs `net`, `nominal` vs `real`, `current` vs `constant` prices). Authoritative state stores only the latest validated SHA-256 baseline on `hbs_tables.current_hash`; optional Excel artifact-version and cell-diff diagnostics are recorded separately when an existing baseline hash changes.
- **SMTP-only consolidated email notifications** — Sends one summary email per monitoring run listing changed table numbers, backed by a persistent `notification_outbox` with retry and deduplication (STARTTLS port 587 or implicit SSL port 465).

---

## Technology Stack

| Layer | Technology |
| --- | --- |
| Frontend | React 18, TypeScript 5, Vite 5, Tailwind CSS, TanStack Query, React Hook Form + Zod, Vitest |
| Backend API | Python 3.12, FastAPI, Pydantic v2, Uvicorn *(single worker `--workers 1`)* |
| Database | PostgreSQL (`psycopg` 3), SQLAlchemy 2, Alembic |
| Acquisition | `requests`, BeautifulSoup4, Playwright (Chromium), source-specific adapters |
| Validation & Diff | `pypdf`, PyMuPDF (`fitz`), `openpyxl`, `pandas`, SHA-256 canonical hashing |
| Notifications | SMTP (`smtplib`, Gmail App Password compatible) |

---

## Architecture Summary

```text
React + TypeScript Frontend (frontend/src/main.tsx)
                │  HTTP / JSON (/api/*, HttpOnly cookie + X-CSRF-Token)
                ▼
FastAPI Backend (backend/app.py · --workers 1)
 ├── backend/routes/auth.py        (login, logout, session status)
 ├── backend/routes/system.py      (health, settings, dashboard, sources, manual-run status, notifications)
 ├── backend/routes/tables.py      (table CRUD, copy-config, verify-api/target, optional Excel artifacts/diffs)
 ├── backend/routes/monitoring.py  (manual runs, queue add/remove, cancel/skip, history, validation evidence)
 └── backend/routes/onboarding.py  (URL inspect, validate, manual upload, interactive browser)
                │
                ▼
Service Layer (services/*) + Composition Root (application/__init__.py)
 ├── MonitorService / MonitoringJobManager (first-pass/final-pass, DB lock, queue, cancellation)
 ├── TwoStageDiscoveryOrchestrator / GenericInteractiveDiscoveryEngine
 ├── InteractiveBrowserService (headed Playwright fallback on Windows desktop)
 ├── ArtifactValidationService / ComparisonService / ExcelDiffService (optional diffs)
 ├── DashboardService / OnboardingService / SchedulerStatusService (manual-run lock/state)
 └── NotificationService ──► EmailService (SMTP only + NotificationOutbox)
                │
                ▼
PostgreSQL (SQLAlchemy models in database/models.py, migrations in alembic/)
```

For full details, see [docs/architecture.md](docs/architecture.md) and [docs/api.md](docs/api.md).

---

## Screenshots

Captured from the running React + FastAPI dashboard (real UI, no synthetic mockups):

| Dashboard Overview | Table Catalog & Actions |
| --- | --- |
| ![Dashboard Overview](docs/images/dashboard-overview-top.png) | ![Table Catalog & Actions](docs/images/dashboard-table-actions.png) |

| Current SHA-256 Baseline State | Manual Monitoring Selection |
| --- | --- |
| ![Current SHA-256 State](docs/images/dashboard-sha256-state.png) | ![Manual Monitoring Selection](docs/images/monitoring-run-stage1.png) |

| Monitoring Run Progress & Results | Analytics & Organization Breakdown |
| --- | --- |
| ![Monitoring Run Progress](docs/images/monitoring-run-stage2.png) | ![Analytics & Organization Breakdown](docs/images/dashboard-analytics-and-tabs.png) |

*(Note: Screenshots reflect the pre-login-gate checkpoint UI; the `"Automated daytime monitoring"` footer text visible in `dashboard-sha256-state.png` is from an earlier build before monitoring became strictly manual on-demand. Fresh Login screen capture can be added in a future docs update.)*

---

## Prerequisites

- **Python 3.12**
- **Node.js 20+** and **npm 10+**
- **PostgreSQL 14+** (running and accessible)
- **Playwright Chromium** (installed via `python -m playwright install chromium`)

---

## Quick Start (Local Development)

### 1. Clone & enter repository root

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

Copy the templates and fill in local values (never commit `.env`):

```powershell
Copy-Item .env.example .env
Copy-Item frontend\.env.example frontend\.env
```

Key backend variables in `.env`:

- `DATABASE_URL` — PostgreSQL SQLAlchemy URL (`postgresql+psycopg://USER:PASSWORD@HOST:PORT/DATABASE`)
- `APP_ENV` — `development` locally; `production` enforces fail-closed authentication and `Secure` cookies
- `AUTH_ENABLED`, `AUTH_USERNAME`, `AUTH_PASSWORD_HASH`, `AUTH_SESSION_SECRET` — API authentication (defaults to `true` in production; generate password hash with `python -m backend.auth --hash-password`)
- `TRUSTED_PROXY_IPS`, `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS` — proxy IP trust, optional Host allowlist, and explicit CORS origins
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USE_TLS`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `NOTIFICATION_RECIPIENT` — SMTP notification settings (use a 16-character Google App Password for Gmail)
- `HEADLESS_BROWSER` — `True` for automated headless runs (visible interactive browser fallback runs on Windows desktop)

### 4. Database migrations (Alembic)

Normal application startup does **not** alter database tables — it only logs a read-only warning if behind Alembic head (`f1e21290c469`).

- **Fresh empty local database:**
  ```powershell
  alembic heads
  alembic upgrade head
  alembic current
  ```
- **Existing or live database:** **Do not** run `alembic upgrade head` without a verified `pg_dump` backup, disposable restore dry-run, and explicit approval. Follow [docs/migration-runbook.md](docs/migration-runbook.md).

### 5. Start the Backend API

> **Single-worker constraint:** Run **exactly one** backend worker (`--workers 1`) for the initial deployment because session revocation and login rate-limiting state are held in process memory. See [docs/deployment.md](docs/deployment.md) for multi-worker requirements.

```powershell
uvicorn backend.app:app --host 127.0.0.1 --port 8000 --workers 1
```

Or using the backend runner module:

```powershell
python -m backend.main
```

OpenAPI interactive docs are served at `http://127.0.0.1:8000/docs` (protected by authentication in production).

### 6. Start the Frontend Dashboard

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5173`. Vite proxies `/api` requests to `http://localhost:8000`.

---

## Testing

### Backend (Python)

`pyproject.toml` excludes `@pytest.mark.live` by default (`addopts = "-m 'not live'"`), and `tests/conftest.py` installs an offline isolation guard blocking external sockets/DNS and unmocked Playwright navigations.

```powershell
pytest tests/test_api_auth_security.py `
       tests/test_database_migrations_policy.py `
       tests/test_verify_api_endpoint_dry_run.py `
       tests/test_excel_content_change_detection.py `
       tests/test_publication_matching_and_async_cleanup.py `
       tests/test_http_403_and_browser_lifecycle_regression.py `
       tests/test_browser_closure_lifecycle_regression.py `
       tests/test_sha256_integrity_verification.py `
       tests/test_zero_byte_validation_gate_regression.py `
       tests/test_baseline_persistence_regression.py `
       tests/test_monitoring_run_results.py `
       tests/test_selective_monitoring_and_hidden.py `
       tests/test_cancellation_acceptance.py `
       tests/test_waiting_for_user_and_resume.py
```

To explicitly run the 3 opt-in live-source tests against external government portals:

```powershell
$env:ALLOW_LIVE_NETWORK = "1"
pytest -m live
```

### Frontend (TypeScript + Vitest)

```powershell
cd frontend
npm run build   # Type-checks (tsc) and builds production bundle
npm test        # Runs Vitest component and auth-flow tests (20 files, 142 tests)
```

---

## Project Status & Known Limitations

- **Verified in latest release-candidate audit:** Backend auth security (`9/9`), real-browser login/session/CSRF/logout E2E, frontend build + Vitest (`142/142`), publication matching & async cleanup (`21/21`), core offline regression suites, local SPA/blob/popup acquisition fixtures, backup → disposable restore → Alembic upgrade verification, and 3/3 explicit `@pytest.mark.live` checks (Census SSL, Census SRS Bulletin API, PMGSY Table 150).
- **Remaining offline backend test failures:** **~168 legacy tests** across older test files fail under the strict offline isolation guard (mostly older `requests.Session.request` mocks, truncated `%PDF-1.4` stubs, or obsolete daytime-window expectations) plus unresolved `tests/test_same_request_acquisition_grouping.py::test_failed_shared_request_records_failure_without_corrupting_others`. Full catalog in [docs/release-audit/failure-classification.md](docs/release-audit/failure-classification.md).
- **Limited live-source verification:** Only 3 live tests were run (`censusindia.gov.in`, `udiseplus.gov.in`, PMGSY); this does not certify all external government portals. `InsecureRequestWarning` was observed during the `censusindia.gov.in` live adapter check.
- **Live PostgreSQL migration pending approval:** Existing database remains at `f7a8b9c0d1e2` (Alembic head: `f1e21290c469`). The only pending migration is `f1e21290c469` (`reconcile_orm_schema`, forward-only). Apply only with explicit approval using [docs/migration-runbook.md](docs/migration-runbook.md).
- **Single-worker constraint:** `--workers 1` required for initial deployment until revocation and rate-limit state move to a shared store.
- **Optional Docker build:** Not verified in the latest audit environment (`com.docker.service` stopped); Windows local hosting is the primary supported target.

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — system layers, manual monitoring lifecycle, baseline vs. optional Excel diff, matching/validation pipeline
- [docs/api.md](docs/api.md) — all 61 registered REST endpoints, auth/CSRF model, error responses
- [docs/deployment.md](docs/deployment.md) — Windows hosting, env config, fresh vs. existing DB migrations, single-worker constraint, optional Docker notes
- [docs/migration-runbook.md](docs/migration-runbook.md) — step-by-step live PostgreSQL backup, disposable restore, migration, and rollback runbook (`f7a8b9c0d1e2` → `f1e21290c469`)
- [docs/developer-guide.md](docs/developer-guide.md) — layout, conventions, adding strategies/adapters/endpoints, offline test guard
- [docs/release-audit/failure-classification.md](docs/release-audit/failure-classification.md) — preserved failure classification, live-test record, and known limitations

---

## Troubleshooting

- **Backend logs warning about Alembic revision mismatch on startup**: Check `alembic current` and `alembic heads`. For an existing database, follow [docs/migration-runbook.md](docs/migration-runbook.md) before upgrading.
- **Production startup fails immediately on auth config**: Ensure `AUTH_SESSION_SECRET` (≥ 32 chars), `AUTH_USERNAME`, and `AUTH_PASSWORD_HASH` (scrypt format, not plaintext `AUTH_PASSWORD`) are set.
- **SMTP delivery fails / times out**: Verify `SMTP_HOST`, `SMTP_PORT` (587 STARTTLS or 465 SSL), and App Password. Test reachability with `python -m utils.smtp_diagnostics`.
- **Playwright browser missing**: Re-run `python -m playwright install chromium` inside the active virtual environment (or `scripts\install_browser_dependencies.ps1`).
- **Frontend build fails with missing `node_modules`**: Run `npm ci` inside `frontend/`.

---

## License

This repository currently includes an **MIT License** file — see [LICENSE](LICENSE).
