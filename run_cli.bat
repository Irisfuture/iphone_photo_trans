@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Please run setup_env.ps1 first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m iphone_photo_transfer.cli %*
