@echo off
setlocal EnableExtensions EnableDelayedExpansion

chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
set "SCRIPT_PATH=%PROJECT_DIR%\sync_attendance.py"
set "PYTHON_EXE=%PROJECT_DIR%\.venv\Scripts\python.exe"
set "PYTHON_ARGS=-X utf8"

REM Main log folder
set "LOG_ROOT=%PROJECT_DIR%\log"

REM Get current month folder name, e.g. Sep-2026
for /f %%M in ('powershell.exe -NoProfile -Command "Get-Date -Format MMM-yyyy"') do set "MONTH_FOLDER=%%M"

REM Monthly log folder
set "LOG_DIR=%LOG_ROOT%\%MONTH_FOLDER%"

REM Create monthly folder if it does not exist
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

cd /d "%PROJECT_DIR%" || exit /b 1

REM Get current date, e.g. 2026-09-08
for /f %%D in ('powershell.exe -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "RUN_DATE=%%D"

REM Daily log inside monthly folder
set "LOG_FILE=%LOG_DIR%\attendance_%RUN_DATE%.log"

echo.>>"%LOG_FILE%"
echo ============================================================>>"%LOG_FILE%"
echo Started: %DATE% %TIME%>>"%LOG_FILE%"

if not exist "%PYTHON_EXE%" (
    echo ERROR: Python venv not found: %PYTHON_EXE%>>"%LOG_FILE%"
    echo Exit code: 9009>>"%LOG_FILE%"
    exit /b 9009
)

echo Python: %PYTHON_EXE%>>"%LOG_FILE%"

(
    echo 1
    echo 3
) | "%PYTHON_EXE%" %PYTHON_ARGS% "%SCRIPT_PATH%" --daily >>"%LOG_FILE%" 2>&1

set "EXIT_CODE=!ERRORLEVEL!"

echo Finished: %DATE% %TIME%>>"%LOG_FILE%"
echo Exit code: !EXIT_CODE!>>"%LOG_FILE%"
echo ============================================================>>"%LOG_FILE%"

exit /b !EXIT_CODE!