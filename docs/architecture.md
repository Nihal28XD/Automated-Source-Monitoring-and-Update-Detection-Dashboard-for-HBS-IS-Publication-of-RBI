# System Architecture

This document describes the actual architecture of **RBI Source Monitor**.

---

## 1. High-Level Layers

1. **Frontend (`frontend/`)**: Single-page React 18 + TypeScript application served by Vite (dev) or static hosting (prod). Entry point: `frontend/src/main.tsx`.
2. **Backend API (`backend/`)**: FastAPI ASGI application with modular routers and Pydantic v2 schemas. Entry point: `backend/app.py` (`uvicorn backend.app:app`).
   - `backend/dependencies.py`: `get_db()` per-request SQLAlchemy session generator.
   - `backend/routes/system.py`: Health, settings, dashboard KPIs/trends, sources, scheduler status, notifications.
   - `backend/routes/tables.py`: Table catalog, CRUD, configuration copy, dry-run API/target verification, artifact history/diff/download.
   - `backend/routes/monitoring.py`: Single-table checks, shared acquisition groups, background monitoring runs, dynamic queue add/remove, cancellation, skip, validation evidence.
   - `backend/routes/onboarding.py`: URL inspection, candidate validation, manual upload fallback, interactive browser session endpoints.
   - `backend/schemas/`: Modular Pydantic request/response models (`common.py`, `system.py`, `tables.py`, `monitoring.py`, `onboarding.py`).
3. **Composition Root (`application/__init__.py`)**: Wires `EmailService` (SMTP), `NotificationService`, `ComparisonService`, `ScraperFactory`, and `MonitorService` via `initialize_services()`.
4. **Services (`services/`)**: Business orchestration, monitoring lifecycle, validation, comparison, browser lifecycle, notifications, dashboard queries.
5. **Scrapers & Adapters (`scrapers/`)**: Acquisition strategies, HTTP client hardening, Playwright scraper, universal discovery, and portal-specific adapters under `scrapers/adapters/`.
6. **Notifications (`email_notifications/`)**: SMTP-only `EmailService` with STARTTLS (port 587) and implicit TLS (port 465).
7. **Database (`database/` & `alembic/`)**: SQLAlchemy 2 ORM models backed by PostgreSQL in production (`psycopg` 3). Alembic is the sole production schema migration authority.

---

## 2. Monitoring Lifecycle

Monitoring runs are **manually triggered** from the dashboard (`POST /api/monitoring/run`).

1. **Run Creation & Concurrency Lock**: `MonitoringJobManager.start_background_run()` acquires a DB-backed run lock (`SchedulerStatusService.acquire_run_lock`) and rejects overlapping runs with `409 Conflict` returning `active_run_id`.
2. **Execution Queue**: Queued tables execute in a background worker thread with heartbeat updates (`last_heartbeat_at`, `current_table_number`, `current_stage`). Users can add or remove queued tables and cancel the run or skip an active table cooperatively via cancellation events.
3. **First-Pass / Final-Pass Policy**: Tables follow configured first-pass timeouts (`TABLE_FIRST_PASS_TIMEOUT_SECONDS`) and can be deferred to final pass with stall/max timeout guards (`TABLE_FINAL_PASS_STALL_SECONDS`, `TABLE_FINAL_PASS_MAX_TIMEOUT_SECONDS`).
4. **Restart Recovery**: On backend startup (`_app_lifespan`), `SchedulerStatusService.recover_interrupted_runs()` reconciles stale `RUNNING` jobs safely without corrupting completed baselines.

---

## 3. Acquisition & Validation Pipeline

Each monitored table runs through `TwoStageDiscoveryOrchestrator`:

1. **Stage 1 — Automated Discovery**:
   - Uses `AcquisitionStrategyManager`, `AutomatedStrategyRunner`, `EndpointScopedDiscovery`, and `UniversalDiscoveryEngine`.
   - Tries configured official APIs, direct HTTP, HTML/listing pages, sitemaps/RSS, source-specific adapters (`cea`, `census`, `dfpd`, `morth`, `mospi`, `pmgsy`, `report_viewer`, `sdg`, `udise`, `upag`), and headless Playwright.
   - HTTP access uses `scrapers/http_client.py` with TLS verification, SSRF checks (`utils/security.py`), timeouts, retries, and per-source rate limiting.
2. **Stage 2 — Interactive Browser Fallback** (when needed):
   - Managed by `InteractiveBrowserService` and `BrowserManager`.
   - Launches a visible browser session on a desktop host so an operator can resolve navigation challenges or pick the right document candidate.
3. **Artifact Validation Gate (`services/artifact_validation_service.py`)**:
   - Rejects empty/zero-byte payloads, HTML error wrappers pretending to be PDF/XLSX/CSV, corrupt ZIP/XLSX archives, and mismatched publication editions.
   - Failed validation **never** overwrites an existing valid SHA-256 baseline.

---

## 4. Hash Comparison & Baseline Persistence

- Every validated artifact computes a **SHA-256** digest and (where supported) a **canonical content hash** (`services/comparison_service.py`, `services/artifact_validation_service.py`) so noisy PDF metadata or formatting differences do not create false positives.
- Latest-only current state is stored in `hbs_tables.current_hash`, `monitoring_state.current_sha256`, and a single `is_current=True` row in `publication_snapshots` (enforced by a unique partial index).
- Excel workbooks also track version history (`publication_artifact_versions`) and cell-level diffs (`workbook_change_records` via `services/excel_diff_service.py`).

---

## 5. SMTP-Only Notification Lifecycle

- During a run, tables classified as updated/changed are collected and deduplicated by `table_number`.
- At the end of a run, `NotificationService.enqueue_consolidated_outbox()` persists **one** `notification_outbox` record containing all changed table numbers (never storing old SHA-256 values).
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
- `hbs_tables` (1) ──► (*) `publication_artifact_versions` ──► (*) `workbook_change_records`
- `hbs_tables` (1) ──► (*) `daily_table_executions` / `daily_table_schedules`
- `monitoring_runs` (1) ──► (0..1) `notification_outbox` (via `monitoring_run_id`)
- `monitoring_runs` / `scheduler_state` / `validation_evidence` / `shared_publication_acquisitions` / `hbs_dataset_definitions` / `alembic_version`

---

## 7. Known Modularization Roadmap

`backend/app.py` (reduced from 3,228 lines to 95 lines) and `backend/schemas.py` (split into 5 focused modules) are modularized. The following large engine files remain intentionally intact to preserve exact runtime behavior and should be decomposed incrementally only with full regression test coverage:

- `services/monitor_service.py` (~4,600 lines)
- `services/interactive_browser_service.py` (~4,500 lines)
- `scrapers/universal_discovery.py` (~4,000 lines)
- `services/dashboard_service.py` (~2,340 lines)
- `services/onboarding_service.py` (~2,040 lines)
