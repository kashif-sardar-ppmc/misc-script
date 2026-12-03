param(
    [string]$ProjectDir = "C:\scripts\attendance_console",
    [string]$TaskName = "PPMC Device Sync Agent"
)

# Installs the Device Sync Agent (for Synergy -> Attendance -> Device Config) as a
# background scheduled task: starts with Windows, runs without anyone logged on,
# restarts itself if it stops. Run once, as Administrator, on the attendance PC:
#
#   powershell.exe -ExecutionPolicy Bypass -File .\install_device_sync_agent.ps1
#
# Remove later with:  schtasks /Delete /TN "PPMC Device Sync Agent" /F

$ErrorActionPreference = "Stop"

$ProjectDir = [System.IO.Path]::GetFullPath($ProjectDir)
$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$AgentScript = Join-Path $ProjectDir "device_sync_agent.py"
$EnvFile = Join-Path $ProjectDir ".env"
$LogDir = Join-Path $ProjectDir "log"
$InstallLog = Join-Path $LogDir "device_sync_agent_install.log"

function Write-Step([string]$Message) {
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message"
    Write-Host $line
    $line | Out-File -FilePath $InstallLog -Append -Encoding utf8
}

foreach ($path in @($AgentScript, $EnvFile)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Not found: $path. Copy the updated attendance_console files to $ProjectDir first, or pass -ProjectDir `"<your attendance_console folder>`"."
    }
}
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
Write-Step "Installing '$TaskName' from $ProjectDir"

# 0. Private Python environment (.venv) inside the project, so the SYSTEM task does not
#    depend on a per-user Python installation
if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Step "Creating .venv..."
    $venvDir = Join-Path $ProjectDir ".venv"
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        & py.exe -3 -m venv $venvDir
    } elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
        & python.exe -m venv $venvDir
    } else {
        throw "Python is not installed. Run setup_remote_desktop.ps1 first or install Python 3."
    }
    if (-not (Test-Path -LiteralPath $VenvPython)) { throw "Could not create $venvDir" }
}

# 1. Device sync settings in .env (no secrets; credentials stay as they are)
$envText = Get-Content -LiteralPath $EnvFile -Raw
if ($envText -notmatch '(?m)^\s*SYNC_DEVICES\s*=') {
    $block = @"

# --- Device sync (added by install_device_sync_agent.ps1) ---
SYNC_DEVICES=first_floor=192.168.18.36,third_floor=192.168.18.35
SYNC_SCHEME=https
SYNC_VERIFY_TLS=false
SYNC_TIMEOUT=20
"@
    Add-Content -LiteralPath $EnvFile -Value $block -Encoding utf8
    Write-Step "Added SYNC_* settings to .env"
} else {
    Write-Step ".env already has SYNC_DEVICES - left unchanged"
}

# 2. Packages (same list as before; nothing new is needed, this only makes sure)
& $VenvPython -m pip install --disable-pip-version-check -q -r (Join-Path $ProjectDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# 3. Check database + both devices before installing anything
Write-Step "Checking database and devices..."
Push-Location $ProjectDir
try {
    & $VenvPython -X utf8 $AgentScript --check
    $checkCode = $LASTEXITCODE
} finally {
    Pop-Location
}
if ($checkCode -ne 0) {
    throw "Check failed (see above). Fix it first - for 'tables missing', run 'python manage.py migrate' in Synergy."
}

# 4. Scheduled task: at startup, as SYSTEM, no time limit, restart on failure
$action = New-ScheduledTaskAction -Execute $VenvPython -Argument "-X utf8 `"$AgentScript`"" -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "Runs Device Config jobs queued from PPMC Synergy (attendance device sync)." -Force | Out-Null
Write-Step "Scheduled task registered"

# 5. Start it now
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 5
$info = Get-ScheduledTask -TaskName $TaskName
Write-Step "Task state: $($info.State)"

Write-Host ""
Write-Host "Done. The agent now runs in the background and starts with Windows."
Write-Host "Check in Synergy: Attendance -> Device Config should show 'Office agent online'."
Write-Host "Agent log: $LogDir\device_sync_yyyy-MM-dd.log"
Write-Host "Stop:  schtasks /End /TN `"$TaskName`"     Remove:  schtasks /Delete /TN `"$TaskName`" /F"
