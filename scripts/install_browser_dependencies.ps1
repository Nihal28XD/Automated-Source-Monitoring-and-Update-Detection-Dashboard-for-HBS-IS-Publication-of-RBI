# ==============================================================================
# RBI Source Monitor - Browser Dependencies Installation Script (Windows)
# ==============================================================================
# Installs Playwright Chromium browser binaries and verifies headless execution.
# ==============================================================================

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

Write-Host "================================================================================" -ForegroundColor Cyan
Write-Host "RBI Source Monitor: Installing Playwright Chromium for Windows" -ForegroundColor Cyan
Write-Host "================================================================================" -ForegroundColor Cyan

# 1. Resolve Python executable (prefer local virtual environment relative to repo root)
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $scriptDir
$pythonExe = ""
if (Test-Path "$projectRoot\venv\Scripts\python.exe") {
    $pythonExe = "$projectRoot\venv\Scripts\python.exe"
} elseif (Test-Path "$projectRoot\.venv\Scripts\python.exe") {
    $pythonExe = "$projectRoot\.venv\Scripts\python.exe"
} elseif (Test-Path "$projectRoot\.venv312\Scripts\python.exe") {
    $pythonExe = "$projectRoot\.venv312\Scripts\python.exe"
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $pythonExe = (Get-Command python).Source
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $pythonExe = "py"
} else {
    Write-Error "Python executable not found. Please activate your virtual environment."
    exit 1
}

Write-Host "Using Python executable: $pythonExe" -ForegroundColor Gray
$pyVer = & $pythonExe -c "import sys; print(sys.version.split()[0])"
Write-Host "Python version: $pyVer" -ForegroundColor Gray

# 2. Check Playwright Python package
Write-Host "`n[1/3] Checking Playwright Python package..." -ForegroundColor Yellow
$hasPw = & $pythonExe -c "import playwright; print('OK')" 2>$null
if ($hasPw -ne "OK") {
    Write-Host "Playwright package missing. Installing via pip..." -ForegroundColor Yellow
    & $pythonExe -m pip install playwright
}
$pwVer = & $pythonExe -c "import playwright; print(getattr(playwright, '__version__', 'installed'))"
Write-Host "Playwright Python package is available (version: $pwVer)." -ForegroundColor Green

# 3. Install Chromium browser binary
Write-Host "`n[2/3] Installing Playwright Chromium browser binary..." -ForegroundColor Yellow
& $pythonExe -m playwright install chromium

# 4. Minimal headless Chromium verification
Write-Host "`n[3/3] Verifying headless Chromium browser launch..." -ForegroundColor Yellow
$env:PYTHONPATH = "$projectRoot"

$verifyScript = @"
import sys
from services.browser_manager import BrowserManager
success, msg, details = BrowserManager.verify_headless_browser(timeout_ms=15000)
print(f'Verification success: {success}')
print(f'Message: {msg}')
if not success:
    sys.exit(1)
"@

& $pythonExe -c $verifyScript

if ($LASTEXITCODE -eq 0) {
    Write-Host "`n================================================================================" -ForegroundColor Green
    Write-Host "SUCCESS: Playwright Chromium verified and ready for dynamic monitoring!" -ForegroundColor Green
    Write-Host "================================================================================" -ForegroundColor Green
} else {
    Write-Host "`n================================================================================" -ForegroundColor Red
    Write-Host "ERROR: Headless Chromium verification failed." -ForegroundColor Red
    Write-Host "Please verify local permissions and ensure Chrome or Edge is available." -ForegroundColor Red
    Write-Host "================================================================================" -ForegroundColor Red
    exit 1
}
