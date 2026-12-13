$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    Write-Host "Creating Python 3.8 virtual environment..." -ForegroundColor Cyan
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3.8 -m venv (Join-Path $PSScriptRoot ".venv")
    } else {
        & python -m venv (Join-Path $PSScriptRoot ".venv")
    }
    if (-not (Test-Path -LiteralPath $python)) {
        throw "Failed to create the virtual environment. Please make sure Python 3.8 is installed."
    }
}

Write-Host "Upgrading pip..." -ForegroundColor Cyan
& $python -m pip install --upgrade pip

Write-Host "Installing pymobiledevice3 without optional tunnel dependencies..." -ForegroundColor Cyan
& $python -m pip install "pymobiledevice3==2.46.2" --no-deps

Write-Host "Installing core dependencies..." -ForegroundColor Cyan
& $python -m pip install -r (Join-Path $PSScriptRoot "requirements-core.txt")

Write-Host "Verifying imports..." -ForegroundColor Cyan
& $python -c "import pymobiledevice3, sv_ttk, construct, cryptography, zeroconf, IPython; print('Dependencies OK')"

Write-Host ""
Write-Host "Environment is ready." -ForegroundColor Green
Write-Host "Next: install Apple Devices from Microsoft Store (confirm UAC), then run the GUI launcher." -ForegroundColor Yellow
