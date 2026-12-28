# API Reference

The FastAPI backend exposes interactive OpenAPI documentation at `/docs` (Swagger UI) and `/redoc`.

All 63 HTTP endpoints are organized under `backend/routes/`.

---

## Conventions & Error Handling

- **Base URL**: `http://127.0.0.1:8000`
- **Content-Type**: `application/json`
- **CORS**: Controlled by `CORS_ALLOWED_ORIGINS` (comma-separated, wildcards rejected). In non-production environments, localhost Vite/React origins (`5173`, `5174`, `4173`, `3000`) are allowed by default.
- **Validation errors**: `422 Unprocessable Entity` (FastAPI/Pydantic) or `400 Bad Request` (business validation).
- **Conflicts**: `409 Conflict` when starting a monitoring run while another run holds the active lock (payload includes `active_run_id`).
- **Unhandled errors**: Return safe `500 Internal Server Error` JSON (`{"detail": "Internal server error."}`) without leaking tracebacks or secrets.
- **Authentication**: Currently designed for trusted local/internal deployment without built-in user auth. Place behind a reverse proxy with authentication/TLS if exposing beyond localhost.

---

## 1. System, Dashboard, Sources, Scheduler & Notifications (`backend/routes/system.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Database connectivity & service health |
| `GET` | `/api/settings` | Non-secret settings summary (passwords/DB credentials masked) |
| `GET` | `/api/dashboard/stats` | Overview KPI counts and status breakdown |
| `GET` | `/api/dashboard/trend` | 7-day monitoring activity trend |
| `GET` | `/api/dashboard/org-stats` | Per-organization table statistics |
| `GET` | `/api/sources` | Source registry list and health summary |
| `GET` | `/api/scheduler/status` | Active lock, run state, and scheduler metadata |
| `GET` | `/api/scheduler/today-executions` | Per-table execution records for today |
| `GET` | `/api/notifications/stats` | Sent/failed notification counts |
| `GET` | `/api/notifications` | Paginated notification log history |

---

## 2. Tables, Configuration & Artifacts (`backend/routes/tables.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/tables/all-brief` | Lightweight catalog list for selectors and queue pickers |
| `GET` | `/api/tables` | Paginated/filtered table list (`search`, `organization`, `status`, `is_hidden`, etc.) |
| `GET` | `/api/tables/{table_number}` | Detailed table view by table number |
| `GET` | `/api/hbs-tables/{table_id}` | Detailed table view by numeric ID |
| `POST` | `/api/tables` | Create a new HBS-IS table |
| `PUT` | `/api/tables/{table_number}` | Update table configuration |
| `PATCH` | `/api/tables/{table_number}/toggle-active` | Enable/disable table |
| `PATCH` | `/api/tables/{table_identifier}/toggle-hidden` | Hide/unhide table from default views (does not disable manual checks) |
| `DELETE` | `/api/tables/{table_identifier}` | Delete table and associated records |
| `GET` | `/api/tables/{table_number}/monitoring-state` | Current SHA-256 baseline and monitoring metadata |
| `GET` | `/api/tables/{table_number}/history` | Recent monitoring history for one table |
| `GET` | `/api/tables/{table_number}/publications` | Publication snapshots for one table |
| `GET` | `/api/tables/{table_identifier}/changes` | Granular Excel workbook cell-level changes |
| `GET` | `/api/tables/{table_identifier}/artifacts` | Stored artifact version list |
| `GET` | `/api/tables/{table_identifier}/artifact-summary` | Baseline vs latest artifact comparison summary |
| `GET` | `/api/tables/{table_identifier}/artifacts/{version_number}/download` | Download a stored artifact version |
| `GET` | `/api/tables/{table_number}/notifications` | Notification logs for one table |
| `POST` | `/api/tables/verify-api` (alias `/api/verify-api`) | Dry-run verification of an official API endpoint |
| `POST` | `/api/tables/verify-target` (alias `/api/verify-target`) | Dry-run verification of a target URL/section |
| `POST` | `/api/tables/copy-configuration/preview` | Preview fields to copy between tables |
| `POST` | `/api/tables/copy-configuration/apply` | Atomically copy selected fields to target tables |
| `POST` | `/api/hbs-tables/{source_table_id}/copy-configuration` | Copy configuration by source table ID |
| `GET` | `/api/tables/{table_number}/copy-configuration` | Fetch copyable fields for a source table |
| `GET` | `/api/tables/{table_ref}/open-source` | Resolve official source URL for opening in browser |

---

## 3. Monitoring & Queue Control (`backend/routes/monitoring.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/tables/{table_number}/check` | Run an immediate check for a single table |
| `POST` | `/api/acquisition-groups/check` | Check a shared acquisition group |
| `GET` | `/api/monitoring/history` | Paginated global monitoring history |
| `POST` | `/api/monitoring/run` | Start a background monitoring run (`force_all`, `table_ids`) |
| `GET` | `/api/monitoring/runs` | List monitoring runs |
| `GET` | `/api/monitoring/runs/active` | Get currently running job (if any) |
| `GET` | `/api/monitoring/runs/{run_id}` | Full live status & per-table results for a run |
| `GET` | `/api/monitoring/runs/{run_id}/tables/{table_id}/evidence` | Validation evidence diagnostics |
| `POST` | `/api/monitoring/runs/{run_id}/cancel` | Cooperatively cancel an active run |
| `POST` | `/api/monitoring/runs/{run_id}/queue/add` | Add tables to an active run's queue |
| `POST` | `/api/monitoring/runs/{run_id}/queue/remove` | Remove pending tables from an active run's queue |
| `GET` | `/api/monitoring/runs/{run_id}/tables/{table_id}/status` | Execution status for one table within a run |
| `POST` | `/api/monitoring/runs/{run_id}/cancel-table` | Skip/cancel the currently executing table in a run |

---

## 4. Discovery, Onboarding & Interactive Browser (`backend/routes/onboarding.py`)

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/onboarding/inspect` | Inspect a URL via `AcquisitionOrchestrator` and discover candidates |
| `POST` | `/api/onboarding/validate-candidate` | Download and validate a discovered candidate URL |
| `POST` | `/api/onboarding/upload-document` | Validate a manually uploaded artifact (base64) |
| `POST` | `/api/onboarding/save` | Save onboarded table configuration and validated baseline |
| `POST` | `/api/onboarding/test-run` | Execute a dry-run monitoring test for an onboarded table |
| `POST` | `/api/onboarding/interactive-browser/start` | Launch a visible interactive Playwright session |
| `GET` | `/api/onboarding/interactive-browser/{session_id}/status` | Poll interactive browser session state |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/inspect` | Inspect current page / candidates inside session |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/validate` | Validate selected candidate from interactive session |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/close` | Close interactive browser session cleanly |
