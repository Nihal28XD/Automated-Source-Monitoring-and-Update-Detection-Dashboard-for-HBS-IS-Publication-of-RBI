#!/usr/bin/env bash
# ==============================================================================
# RBI Source Monitor - Browser Dependencies Installation Script (Linux / Docker)
# ==============================================================================
# Installs Playwright Chromium browser binaries and required OS shared libraries
# (libnss3, libatk, libcups, libdrm, libgbm, libasound, libxkbcommon, etc.).
# ==============================================================================

set -euo pipefail

echo "================================================================================"
echo "RBI Source Monitor: Installing Playwright Chromium & System Dependencies"
echo "================================================================================"

# Resolve python binary
if command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_CMD="python"
else
    echo "ERROR: Neither 'python3' nor 'python' was found on PATH." >&2
    exit 1
fi

echo "Using Python executable: $($PYTHON_CMD -c 'import sys; print(sys.executable)')"
echo "Python version: $($PYTHON_CMD -c 'import sys; print(sys.version.split()[0])')"
echo "Host platform: $(uname -s) $(uname -m)"

# 1. Verify Playwright Python package is installed
echo ""
echo "[1/3] Checking Playwright Python package..."
if ! $PYTHON_CMD -c "import playwright" 2>/dev/null; then
    echo "Playwright Python package is missing. Installing via pip..."
    $PYTHON_CMD -m pip install --upgrade pip
    $PYTHON_CMD -m pip install playwright
fi
PLAYWRIGHT_VERSION=$($PYTHON_CMD -c "import playwright; print(getattr(playwright, '__version__', 'installed'))")
echo "Playwright Python package is available (version: ${PLAYWRIGHT_VERSION})."

# 2. Install Chromium browser binary and host OS dependencies
echo ""
echo "[2/3] Installing Playwright Chromium binary and system OS dependencies..."
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/ms-playwright}"
mkdir -p "${PLAYWRIGHT_BROWSERS_PATH}"

# Check if running as root or with sudo available
if [ "$(id -u)" -eq 0 ]; then
    echo "Running as root: executing 'playwright install --with-deps chromium' directly..."
    $PYTHON_CMD -m playwright install --with-deps chromium
else
    echo "Running as non-root user ($(whoami))..."
    if command -v sudo >/dev/null 2>&1; then
        echo "Attempting system dependency installation with sudo..."
        sudo $PYTHON_CMD -m playwright install-deps chromium || {
            echo "Notice: sudo install-deps failed or was restricted. Attempting browser-only install..."
        }
    else
        echo "Notice: sudo is not available. Installing browser binaries..."
    fi
    $PYTHON_CMD -m playwright install chromium
fi

# 3. Minimal headless Chromium verification
echo ""
echo "[3/3] Verifying headless Chromium browser launch..."
export PYTHONPATH="${PYTHONPATH:-.}:rbi-source-monitor"
if $PYTHON_CMD -c "
from services.browser_manager import BrowserManager
success, msg, details = BrowserManager.verify_headless_browser(timeout_ms=15000)
print(f'Verification result: {success}')
print(f'Details: {msg}')
if not success:
    sys.exit(1)
"; then
    echo ""
    echo "================================================================================"
    echo "SUCCESS: Playwright Chromium browser verified and ready for dynamic monitoring!"
    echo "================================================================================"
    exit 0
else
    echo ""
    echo "================================================================================"
    echo "ERROR: Headless Chromium verification failed."
    echo "Remediation on Debian/Ubuntu hosts:"
    echo "  sudo apt-get update && sudo apt-get install -y \\"
    echo "    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \\"
    echo "    libdrm2 libgbm1 libasound2 libxkbcommon0 libxcomposite1 \\"
    echo "    libxdamage1 libxfixes3 libxrandr2 libpango-1.0-0 libcairo2"
    echo "================================================================================"
    exit 1
fi
