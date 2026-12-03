@echo off
REM Double-click to open the Device Sync dashboard in your browser.
title Device Sync UI
cd /d "%~dp0"
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -X utf8 device_sync_ui.py %*
) else (
    python -X utf8 device_sync_ui.py %*
)
pause
