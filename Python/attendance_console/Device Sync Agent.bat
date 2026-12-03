@echo off
REM Double-click to let the Synergy "Device Config" page reach the attendance devices.
REM Keep this window open while the page is used.
title Device Sync Agent
cd /d "%~dp0"
set "PYTHONUTF8=1"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -X utf8 device_sync_agent.py %*
) else (
    python -X utf8 device_sync_agent.py %*
)
pause
