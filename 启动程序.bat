@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo Please run setup_env.ps1 first.
    pause
    exit /b 1
)

start "" ".venv\Scripts\pythonw.exe" "run_gui.pyw"
