# Optional Docker build for the RBI Source Monitor FastAPI backend.
# NOTE: Containers run Playwright in HEADLESS mode only. Visible headed interactive
# browser recovery (Playwright launched with headless=False) requires a desktop GUI
# session (such as local Windows hosting) and is NOT supported inside this container.

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    HEADLESS_BROWSER=true \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install system utilities, PostgreSQL client libraries, and build tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    ca-certificates \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Install production Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r requirements.txt

# Install Playwright Chromium binary and required Linux OS libraries
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# Copy application source (secrets, DBs, logs, artifacts, venvs excluded via .dockerignore)
COPY . .

# Verify headless Chromium can launch at build time
RUN python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); b = p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu']); print('Playwright Chromium verification SUCCESS:', b.version); b.close(); p.stop()"

EXPOSE 8000

# Apply PostgreSQL migrations explicitly before starting uvicorn in deployment:
#   alembic upgrade head
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000"]
