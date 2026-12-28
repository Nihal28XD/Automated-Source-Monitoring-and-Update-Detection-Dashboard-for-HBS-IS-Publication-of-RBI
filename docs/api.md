# API Reference

The FastAPI backend exposes interactive OpenAPI documentation at `/docs` (Swagger UI) and `/redoc`. In production (`APP_ENV=production`), `/docs`, `/redoc`, and `/openapi.json` require authentication like other operational routes.

There are **61 registered `/api/*` HTTP endpoints** across 5 routers in `backend/routes/`.

---

## Conventions, Authentication & Security

- **Base URL**: `http://127.0.0.1:8000`
- **Content-Type**: `application/json`
- **CORS**: Controlled by `CORS_ALLOWED_ORIGINS` (comma-separated explicit origins; wildcards stripped; empty in production when unset). `allow_credentials=True` is paired with explicit `allow_methods` (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`) and `allow_headers` (`Authorization`, `Content-Type`, `X-CSRF-Token`, `Accept`, `Origin`).
- **Response security headers**: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, and `Cache-Control: no-store` on `/api/auth/*`.
- **Error responses**:
  - `400 Bad Request` — business validation error or invalid `Host` header (when `ALLOWED_HOSTS` is configured).
  - `401 Unauthorized` — missing, invalid, expired, or revoked authentication session (`WWW-Authenticate: Bearer`).
  - `403 Forbidden` — missing/invalid CSRF token or disallowed `Origin`/`Referer` header.
  - `409 Conflict` — monitoring run lock already held (payload includes `active_run_id`).
  - `422 Unprocessable Entity` — FastAPI/Pydantic request validation error.
  - `429 Too Many Requests` — login rate limit exceeded (`Retry-After` header returned).
  - `500 Internal Server Error` — safe JSON error (`{"detail": "Internal server error."}`) without tracebacks or secrets.

### Authentication & Session Model (`backend/auth.py`, `backend/routes/auth.py`)

- **Enforcement**: Controlled by `AUTH_ENABLED`. Defaults to **`true` in production** (`APP_ENV=production` or `ENVIRONMENT=production`, fail-closed) and `false` in local development/test unless explicitly enabled.
- **Fail-closed production startup**: `validate_auth_config()` runs on startup lifespan and aborts if `AUTH_SESSION_SECRET` is missing or shorter than 32 characters, plaintext `AUTH_PASSWORD` is used instead of `AUTH_PASSWORD_HASH`, or no valid user accounts are configured (`AUTH_USERNAME` + `AUTH_PASSWORD_HASH` or `AUTH_USERS_JSON`).
- **Password hashing**: Stdlib `scrypt` (`n=2**14, r=8, p=1, dklen=32`) with random 16-byte salt and constant-time `hmac.compare_digest` verification (dummy hash equalization mitigates timing-based username enumeration). Generate hashes with `python -m backend.auth --hash-password`.
- **Session tokens**: HMAC-SHA256 signed tokens with `sub`, `role`, `iat`, `exp`, and `jti`. TTL is configured via `AUTH_SESSION_TTL_SECONDS` (default `28800`s / 8 hours, clamped to `300`–`86400`s).
- **Cookie & Bearer transport**:
  - Browser logins set an `HttpOnly`, `SameSite=Lax` (`Secure` in production / when `AUTH_COOKIE_SECURE=true`) session cookie (`rbi_session`) plus a non-HttpOnly CSRF cookie (`rbi_csrf`). No passwords or session tokens are stored in `localStorage` or `sessionStorage`.
  - Programmatic API clients may pass `Authorization: Bearer <token>`; Bearer requests bypass cookie CSRF checks.
- **CSRF & Origin/Host protection**:
  - All state-changing cookie-authenticated requests (`POST`, `PUT`, `PATCH`, `DELETE`) require both a valid `Origin`/`Referer` header (rejecting `null` and unconfigured cross-origin requests) and an `X-CSRF-Token` header matching the `rbi_csrf` cookie **and** its HMAC signature bound to the session `jti` (`<nonce>.<hmac_sha256(secret, "csrf:<jti>:<nonce>")>`), preventing cookie-injection bypasses.
  - `POST /api/auth/login` and `POST /api/auth/logout` also validate `Origin`/`Referer` when present.
  - `ALLOWED_HOSTS` optionally enables strict `Host` header validation.
- **Logout & revocation**: `POST /api/auth/logout` revokes the token's `jti` in memory (`_REVOKED_JTIS`, bounded by expiration pruning) and clears `rbi_session` and `rbi_csrf` with matching cookie attributes.
- **Proxy-aware rate limiting**: `LoginRateLimiter` tracks sliding-window per-IP (`AUTH_LOGIN_MAX_ATTEMPTS`) and per-username (`AUTH_LOGIN_USER_MAX_ATTEMPTS`) attempts over `AUTH_LOGIN_WINDOW_SECONDS`. `X-Forwarded-For` is ignored unless the peer IP belongs to `TRUSTED_PROXY_IPS`.
- **Single-worker constraint**: Because token revocation and login rate-limiting state are held in process memory, run **exactly one** backend worker (`--workers 1`) for the initial deployment. See [docs/deployment.md](deployment.md) for multi-worker requirements.

---

## 1. Authentication (`backend/routes/auth.py`) — 3 endpoints

All three auth endpoints are public (no prior session required).

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/auth/login` | Validate credentials, apply rate limit, issue `rbi_session` (`HttpOnly`) + signed `rbi_csrf` cookies |
| `POST` | `/api/auth/logout` | Revoke active session `jti` and clear authentication cookies |
| `GET` | `/api/auth/session` | Return current session metadata (`authenticated`, `auth_required`, `username`, `role`, `expires_at`, `csrf_token`) |

---

## 2. System, Dashboard, Sources, Run Status & Notifications (`backend/routes/system.py`) — 9 endpoints

`/api/health` is public; all other endpoints require authentication when `AUTH_ENABLED=true`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Database connectivity & service health (public) |
| `GET` | `/api/settings` | Non-secret settings summary (passwords/DB credentials masked) |
| `GET` | `/api/dashboard/stats` | Overview KPI counts and status breakdown |
| `GET` | `/api/dashboard/trend` | 7-day monitoring activity trend |
| `GET` | `/api/dashboard/org-stats` | Per-organization table statistics |
| `GET` | `/api/sources` | Source registry list and health summary |
| `GET` | `/api/scheduler/status` | Live manual monitoring run state and lock metadata (polled by dashboard UI; no automatic scheduler exists) |
| `GET` | `/api/notifications/stats` | Sent/failed/pending notification counts |
| `GET` | `/api/notifications` | Paginated notification log history |

---

## 3. Tables, Configuration & Artifacts (`backend/routes/tables.py`) — 26 endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/tables/all-brief` | Lightweight catalog list for selectors and queue pickers |
| `GET` | `/api/tables` | Paginated/filtered table list (`search`, `status`, `active`, `frequency`, `access_method`, `config_filter`, `hidden`, `sort_by`, `sort_order`, `all`) |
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
| `GET` | `/api/tables/{table_identifier}/changes` | Optional granular Excel workbook cell-level diff records |
| `GET` | `/api/tables/{table_identifier}/artifacts` | Optional stored Excel artifact version list |
| `GET` | `/api/tables/{table_identifier}/artifact-summary` | Baseline vs latest artifact comparison summary |
| `GET` | `/api/tables/{table_identifier}/artifacts/{version_number}/download` | Download a stored artifact version |
| `GET` | `/api/tables/{table_number}/notifications` | Notification logs for one table |
| `POST` | `/api/tables/verify-api` | Dry-run verification of an official API endpoint |
| `POST` | `/api/verify-api` | Alias for `/api/tables/verify-api` |
| `POST` | `/api/tables/verify-target` | Dry-run verification of a target URL/section |
| `POST` | `/api/verify-target` | Alias for `/api/tables/verify-target` |
| `POST` | `/api/tables/copy-configuration/preview` | Preview fields to copy between tables |
| `POST` | `/api/tables/copy-configuration/apply` | Atomically copy selected fields to target tables |
| `POST` | `/api/hbs-tables/{source_table_id}/copy-configuration` | Copy configuration by source table ID |
| `GET` | `/api/tables/{table_number}/copy-configuration` | Fetch copyable fields for a source table |
| `GET` | `/api/tables/{table_ref}/open-source` | Resolve official source URL for opening in browser |

---

## 4. Manual Monitoring & Queue Control (`backend/routes/monitoring.py`) — 13 endpoints

All monitoring executions are **manually triggered** via explicit dashboard actions or these endpoints.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/tables/{table_number}/check` | Run an immediate check for a single table (optional `?check_group=true`) |
| `POST` | `/api/acquisition-groups/check` | Check a shared acquisition group |
| `GET` | `/api/monitoring/history` | Paginated global monitoring history |
| `POST` | `/api/monitoring/run` | Start a manual monitoring run (`force_all`, `table_ids`, `background` defaults to `true`) |
| `GET` | `/api/monitoring/runs` | List monitoring runs |
| `GET` | `/api/monitoring/runs/active` | Get currently running job (if any) |
| `GET` | `/api/monitoring/runs/{run_id}` | Full live status & per-table results for a run |
| `GET` | `/api/monitoring/runs/{run_id}/tables/{table_number}/validation-evidence` | Validation evidence diagnostics for a table in a run |
| `POST` | `/api/monitoring/runs/{run_id}/cancel` | Cooperatively cancel an active run |
| `POST` | `/api/monitoring/runs/{run_id}/queue/add` | Add tables to an active run's queue |
| `POST` | `/api/monitoring/runs/{run_id}/queue/remove` | Remove pending tables from an active run's queue |
| `GET` | `/api/monitoring/runs/{run_id}/tables/{table_id}/status` | Execution status for one table within a run |
| `POST` | `/api/monitoring/runs/{run_id}/cancel-table` | Skip/cancel the currently executing table in a run |

---

## 5. Discovery, Onboarding & Interactive Browser (`backend/routes/onboarding.py`) — 10 endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/onboarding/inspect` | Inspect a URL via `TwoStageDiscoveryOrchestrator` and discover candidates |
| `POST` | `/api/onboarding/validate-candidate` | Download and validate a discovered candidate URL |
| `POST` | `/api/onboarding/upload-document` | Validate a manually uploaded artifact (base64) |
| `POST` | `/api/onboarding/save` | Save onboarded table configuration and validated baseline |
| `POST` | `/api/onboarding/test-run` | Execute a dry-run monitoring test for an onboarded table |
| `POST` | `/api/onboarding/interactive-browser/start` | Launch a visible interactive Playwright session |
| `GET` | `/api/onboarding/interactive-browser/{session_id}/status` | Poll interactive browser session state |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/inspect` | Inspect current page / candidates inside session |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/validate-candidate` | Validate selected candidate from interactive session |
| `POST` | `/api/onboarding/interactive-browser/{session_id}/close` | Close interactive browser session cleanly |
