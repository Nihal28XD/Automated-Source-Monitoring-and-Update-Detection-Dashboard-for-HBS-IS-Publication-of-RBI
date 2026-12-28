# Developer Guide

## 1. Repository Layout

```text
rbi-source-monitor/
├── alembic/                      # Authoritative PostgreSQL migrations (do not rewrite history)
├── application/                  # Service composition root (initialize_services, run_single_pass)
├── backend/                      # FastAPI entry point, auth.py, dependencies.py, routes/, schemas/
├── config/                       # Settings loading & logging configuration
├── database/                     # SQLAlchemy engine/session, ORM models, seed/source registry
├── docs/                         # Architecture, API, deployment, runbook, audit docs & screenshots
│   ├── images/                   # Real application screenshots referenced by README
│   └── release-audit/            # Preserved failure classification & audit record
├── email_notifications/          # SMTP-only EmailService
├── frontend/                     # React + TypeScript + Vite dashboard & Vitest tests
├── scrapers/                     # Acquisition strategies, HTTP client, matching, Playwright, adapters/
├── scripts/                      # Operational helper scripts (browser install, live checks)
├── services/                     # Core orchestration, validation, comparison, browser, notifications
├── tests/                        # Pytest backend tests (unit, integration, API, migration, live)
├── tools/                        # SQLite-to-PostgreSQL migration & verification utilities
├── utils/                        # Cancellation, constants, exceptions, helpers, security, SSL, SMTP diag
├── .github/workflows/ci.yml      # GitHub Actions CI pipeline
├── .dockerignore
├── .env.example
├── .gitignore
├── alembic.ini
├── Dockerfile
├── pyproject.toml
├── requirements.txt
└── requirements-dev.txt
```

Runtime directories excluded from Git: `data/`, `logs/`, `config/certs/`, `frontend/node_modules/`, `frontend/dist/`, `venv/`, `.venv/`, `__pycache__/`, `.pytest_cache/`.

---

## 2. Coding Conventions

- **Python**: Python 3.12, type annotations (`from __future__ import annotations`), line length 120, `ruff` rules in `pyproject.toml`.
- **TypeScript / React**: Strict TypeScript (`tsc` must pass with zero errors via `npm run build`), functional components, TanStack Query for server state, Zod for form validation.
- **Authentication**: Keep all protected endpoints behind `auth_and_csrf_middleware` in `backend/app.py`. Do not store passwords or session tokens in `localStorage` or `sessionStorage`. Remember that in-memory revocation and rate limiting require `--workers 1` until backed by a shared store.
- **Monitoring mode**: Monitoring is strictly manual / on-demand. Do not introduce automatic background schedulers.
- **Database**: Never put DDL inside `get_session()` or request handlers. Create a new Alembic revision for every schema change (`alembic revision -m "describe_change"`).
- **Secrets**: Never hardcode or log credentials, API keys, or `.env` values. Use `settings.database_url_masked` when logging DB URLs.
- **Notifications**: SMTP only via `EmailService`. Do not re-introduce HTTPS providers or OAuth flows.

---

## 3. Adding a New Acquisition Strategy

1. Review `scrapers/base_scraper.py`, `scrapers/acquisition_strategy_manager.py`, and `services/automated_strategy_runner.py`.
2. Implement the new scraper or strategy subclassing `BaseScraper` (or implementing the strategy runner interface).
3. Register it in `scrapers/scraper_factory.py` / `AcquisitionStrategyManager` so `AUTO` mode discovers it cleanly.
4. Ensure all fetched payloads pass `ArtifactValidationService.verify_acquisition_integrity()` before being accepted as a baseline.
5. Add mocked unit tests in `tests/` using `ProductionHTTPClient.send_request` mocks and valid PDF/XLSX/CSV fixture bytes (never contact live sites in normal CI tests).

---

## 4. Adding a Source-Specific Adapter

1. Copy the structure of an existing adapter in `scrapers/adapters/` (e.g., `cea_adapter.py` or `sdg_adapter.py`) subclassing `BaseAdapter`.
2. Register the adapter in `scrapers/adapters/__init__.py`.
3. Add deterministic HTML/JSON fixture tests under `tests/`.

---

## 5. Adding or Modifying an API Endpoint

1. Add or update the Pydantic request/response schema in `backend/schemas/{system,tables,monitoring,onboarding}.py` and re-export it in `backend/schemas/__init__.py`.
2. Add the route handler to the matching router in `backend/routes/{auth,system,tables,monitoring,onboarding}.py` using `db: Session = Depends(get_db)`.
3. Update the typed API client under `frontend/src/api/` and types in `frontend/src/types/index.ts`.
4. Update [docs/api.md](api.md) so the documented endpoint list matches actual registered routes.
5. Add FastAPI `TestClient` tests overriding `get_db` with an isolated SQLite session.

---

## 6. Writing & Running Tests

- **Offline isolation guard**: `tests/conftest.py` installs an autouse `offline_isolation_guard` that blocks non-loopback `socket.connect` / `socket.getaddrinfo`, unmocked `InteractiveBrowserManager.start_session` live-URL launches, and direct sync/async Playwright `Page.goto` calls to external hosts unless local `route_handlers` / `page.route` interception is registered or the test is marked `@pytest.mark.live` (or `ALLOW_LIVE_NETWORK=1`).
- **Markers** (defined in `pyproject.toml`): `unit`, `integration`, `db_integration`, `browser_fixture`, `api`, `migration`, `live`.
- `pyproject.toml` configures `addopts = "-m 'not live'"` so normal `pytest` runs never contact external sites.
- To explicitly run live tests against external government portals:
  ```powershell
  $env:ALLOW_LIVE_NETWORK = "1"
  pytest -m live
  ```
- For SQLite in-memory tests that run background worker threads, use `connect_args={"check_same_thread": False}` and `poolclass=StaticPool`.
- Frontend tests live in `frontend/src/test/*.test.tsx` and run via `npm test`.

---

## 7. Debugging Tips

- **Check Alembic state**: `alembic current` and `alembic heads`.
- **Inspect API schema**: Visit `http://127.0.0.1:8000/docs` while Uvicorn is running (requires authentication in production mode).
- **Generate password hash**: `python -m backend.auth --hash-password`.
- **SMTP connectivity**: Run `python -m utils.smtp_diagnostics` to test TCP/TLS reachability to `SMTP_HOST:SMTP_PORT`.
- **SSL/TLS issues with government sites**: Inspect `utils/ssl_helper.py` and confirm `config/certs/` is writable locally (never weaken `verify=True` checks).
