# System Architecture

This document describes the actual architecture of **RBI Source Monitor**.

---

## 1. High-Level Layers

1. **Frontend (`frontend/`)**: Single-page React 18 + TypeScript application served by Vite (dev) or static hosting (prod). Entry point: `frontend/src/main.tsx`.
   - Includes authentication context (`frontend/src/context/AuthContext.tsx`), login page (`frontend/src/pages/LoginPage.tsx`), protected routes (`frontend/src/components/auth/ProtectedRoute.tsx`), and cookie/CSRF-aware API client (`frontend/src/api/client.ts`, `frontend/src/api/auth.ts`).
2. **Backend API (`backend/`)**: FastAPI ASGI application with modular routers, authentication middleware, and Pydantic v2 schemas. Entry point: `backend/app.py` (`uvicorn backend.app:app --workers 1`).
   - `backend/auth.py` (639 lines): `scrypt` password hashing, HMAC-SHA256 session tokens, session-bound signed CSRF tokens, Origin/Host checks, proxy-aware login rate limiting, in-memory JTI revocation, and fail-closed production validation.
   - `backend/dependencies.py`: `get_db()` per-request SQLAlchemy session generator and `get_allowed_origins()` CORS helper.
   - `backend/routes/auth.py`: Login, logout, and session-status endpoints.
   - `backend/routes/system.py`: Health, settings, dashboard KPIs/trends, sources, live manual-run status (`/api/scheduler/status`), notifications.
   - `backend/routes/tables.py`: Table catalog, CRUD, configuration copy, dry-run API/target verification, artifact history/diff/download.
   - `backend/routes/monitoring.py`: Single-table checks, shared acquisition groups, manual monitoring runs, dynamic queue add/remove, cancellation, skip, validation evidence.
   - `backend/routes/onboarding.py`: URL inspection, candidate validation, manual upload fallback, interactive browser session endpoints.
   - `backend/schemas/`: Modular Pydantic request/response models (`common.py`, `system.py`, `tables.py`, `monitoring.py`, `onboarding.py`).
   - Middleware ordering: `CORSMiddleware` wraps outermost around `auth_and_csrf_middleware` so short-circuit `400`/`401`/`403` responses include CORS headers for cross-origin browsers.
3. **Composition Root (`application/__init__.py`)**: Wires `EmailService` (SMTP), `NotificationService`, `ComparisonService`, `ScraperFactory`, and `MonitorService` via `initialize_services()`.
4. **Services (`services/`)**: Business orchestration, monitoring lifecycle, validation, comparison, browser lifecycle, notifications, dashboard queries.
5. **Scrapers & Adapters (`scrapers/`)**: Acquisition strategies, HTTP client hardening, Playwright discovery/download, publication matching (`scrapers/discovery.py`), and portal-specific adapters under `scrapers/adapters/`.
6. **Notifications (`email_notifications/`)**: SMTP-only `EmailService` with STARTTLS (port 587) and implicit TLS (port 465).
7. **Database (`database/` & `alembic/`)**: SQLAlchemy 2 ORM models backed by PostgreSQL in production (`psycopg` 3). Alembic is the sole production schema migration authority.

---

## 2. Manual Monitoring Lifecycle (No Automatic Scheduler)

There is **no automatic background monitoring scheduler** in RBI Source Monitor. Every monitoring run is **manually triggered** through an explicit dashboard action or documented API request (`POST /api/monitoring/run` or `POST /api/tables/{table_number}/check`). On-demand runs do not schedule `next_check_at`.

1. **Run Creation & DB-Backed Concurrency Lock**: `MonitoringJobManager.start_background_run()` acquires a database-backed run lock (`SchedulerStatusService.acquire_run_lock`) and rejects overlapping runs with `409 Conflict` returning `active_run_id`.
2. **Execution Queue**: Queued tables execute in a background worker thread with heartbeat updates (`last_heartbeat_at`, `current_table_number`, `current_stage`). Operators can add or remove queued tables, cancel the run, or skip an active table cooperatively via cancellation events.
3. **First-Pass / Final-Pass Policy**: Tables follow configured first-pass timeouts (`TABLE_FIRST_PASS_TIMEOUT_SECONDS`) and can be deferred to final pass with stall/max timeout guards (`TABLE_FINAL_PASS_STALL_SECONDS`, `TABLE_FINAL_PASS_MAX_TIMEOUT_SECONDS`).
4. **Restart Recovery**: On backend startup (`_app_lifespan`), the app validates production auth config, checks the Alembic revision read-only (logs a warning if behind head; never modifies the schema), and calls `SchedulerStatusService.recover_interrupted_runs()` to reconcile stale `RUNNING` jobs safely without corrupting completed baselines.
5. **Single-Worker Requirement**: Token revocation (`_REVOKED_JTIS`) and login rate-limiting counters (`LoginRateLimiter`) are stored in process memory. Initial deployment supports **one backend worker only** (`--workers 1`). See [docs/deployment.md](deployment.md) for multi-worker requirements.

*(Note: Legacy table/route names `scheduler_state` and `GET /api/scheduler/status` are retained solely to store/poll manual monitoring run state and lock diagnostics.)*

---

## 3. Acquisition, Matching & Validation Pipeline

Each monitored table runs through `TwoStageDiscoveryOrchestrator`:

1. **Stage 1 — Automated Discovery**:
   - Uses `AcquisitionStrategyManager`, `AutomatedStrategyRunner`, `EndpointScopedDiscovery`, `GenericInteractiveDiscoveryEngine`, and `UniversalDiscoveryEngine`.
   - Tries configured official APIs, direct HTTP, HTML/listing pages, sitemaps/RSS, source-specific adapters (`cea`, `census`, `dfpd`, `morth`, `mospi`, `pmgsy`, `report_viewer`, `sdg`, `udise`, `upag`), and headless Playwright.
   - HTTP access uses `scrapers/http_client.py` with TLS verification, SSRF checks (`utils/security.py`), timeouts, retries, and per-source rate limiting.
   - `PublicationFamilyMatcher` (`scrapers/discovery.py`) enforces mutually exclusive statistical qualifier conflict checks (`gross`/`net`, `nominal`/`real`, `constant`/`current` with price context, `rural`/`urban`, `export`/`import`, `direct`/`indirect`, `domestic`/`external`, `asset`/`liability`, `wholesale`/`consumer|retail|cpi`), requires all distinctive tokens for short (`<= 3`-token) targets, and expands standard acronyms (`gva`, `nva`, `gsva`, `nsva`, `gdp`, `gsdp`, `nsdp`, etc.).
2. **Stage 2 — Interactive Browser Fallback** (when needed):
   - Managed by `InteractiveBrowserService` and `BrowserManager`.
   - Launches a visible browser session on a desktop host so an operator can resolve navigation challenges or pick the right document candidate. Normal pages without anti-bot challenges stay `ACTIVE`; `WAITING_FOR_USER` is reserved for anti-bot/verification challenges.
3. **Artifact Validation Gate (`services/artifact_validation_service.py`)**:
   - `verify_acquisition_integrity()` performs strict structural validation: rejects empty/zero-byte payloads, corrupt PDFs (e.g., 0 pages or unreadable), HTML error/landing pages pretending to be PDF/XLSX/CSV, corrupt ZIP/XLSX archives, and mismatched publication editions.
   - *(Note: the lightweight helper `validate_and_hash_bytes()` performs magic-byte checks only; `MonitorService` gates baselines with `verify_acquisition_integrity()`.)*
   - Failed validation **never** overwrites an existing valid SHA-256 baseline.

---

## 4. Current SHA-256 Baseline vs. Optional Excel Diff Records

- Every validated artifact computes a **SHA-256** digest (and, where supported, a **canonical content hash**) so noisy PDF metadata or ZIP/formatting differences do not create false positives.
- **Authoritative latest-only baseline** (simplified single-current-hash design, migration `e6f7a8b9c0d1`):
  - Stored on `hbs_tables.current_hash` (and mirrored on `monitoring_state.current_sha256` and a single `is_current=True` row in `publication_snapshots` enforced by a unique partial index).
  - First valid acquisition records status `BASELINE_ESTABLISHED` and sets `hbs_tables.current_hash` **without** creating a `publication_artifact_versions` row on Run 1.
  - Subsequent unchanged checks return `NO_NEW_DATA` without updating `last_data_change_at` or sending notifications.
  - Subsequent validated hash changes return `NEW_DATA_DETECTED` and update `current_hash` and `last_data_change_at`.
- **Optional Excel artifact-version & cell-diff records** (`services/excel_diff_service.py`):
  - `ExcelDiffService.record_diff_and_version()` is called optionally **only when an existing baseline hash changes** on an Excel workbook to persist `publication_artifact_versions` and `workbook_change_records` (exposed via `/api/tables/{table_identifier}/artifacts` and `/changes`).
  - These records are diagnostic detail and are **not** the authoritative baseline comparison store.

---

## 5. SMTP-Only Notification Lifecycle

- During a run, tables classified as updated/changed are collected and deduplicated by `table_number`.
- At the end of a run, `NotificationService.enqueue_consolidated_outbox()` persists **one** `notification_outbox` record containing all changed table numbers.
- `NotificationService.dispatch_outbox_entry()` calls `EmailService.send_bulk_email()` directly over SMTP (STARTTLS or implicit SSL 465).
- Failed deliveries remain `PENDING` with incremented `retry_count` (or `FAILED` after `max_retries`) and are never silently marked `SENT`.
- `retry_pending_outbox()` retries unsent outbox rows without re-acquiring source documents.

---

## 6. Database Relationships

Core PostgreSQL tables (`database/models.py`):

- `sources` (1) ──► (*) `hbs_tables`
- `hbs_tables` (1) ──► (0..1) `monitoring_state`
- `hbs_tables` (1) ──► (*) `publication_snapshots` (at most one `is_current = true`)
- `hbs_tables` (1) ──► (*) `monitoring_history`
- `hbs_tables` (1) ──► (*) `notification_logs`
- `hbs_tables` (1) ──► (*) `publication_artifact_versions` ──► (*) `workbook_change_records` *(optional Excel diff detail)*
- `hbs_tables` (1) ──► (*) `daily_table_executions` / `daily_table_schedules` *(retained legacy schema tables; no automatic scheduler writes to them)*
- `monitoring_runs` (1) ──► (0..1) `notification_outbox` (via `monitoring_run_id`)
- `monitoring_runs` / `scheduler_state` / `validation_evidence` / `shared_publication_acquisitions` / `hbs_dataset_definitions` / `alembic_version`

---

## 7. Known Modularization Roadmap

`backend/app.py` (145 lines) and `backend/schemas/` (5 focused modules) are modularized. The following large engine files remain intentionally intact to preserve exact runtime behavior and should be decomposed incrementally only with full regression test coverage:

- `services/monitor_service.py` (4,887 lines)
- `services/interactive_browser_service.py` (4,771 lines)
- `scrapers/universal_discovery.py` (4,273 lines)
- `services/dashboard_service.py` (2,587 lines)
- `services/onboarding_service.py` (2,174 lines)
