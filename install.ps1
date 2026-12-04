# agent-killswitch installer / starter for Windows PowerShell.
# Starts the kill switch daemon (Python, stdlib only — no pip packages).
# Usage:
#   .\install.ps1                install (if needed) and start in background
#   .\install.ps1 -StartOnly     just start (skip install checks)
#   .\install.ps1 -Foreground    run in the foreground (Ctrl+C to stop)
#   .\install.ps1 -Stop          stop a background instance
param(
    [switch]$StartOnly,
    [switch]$Foreground,
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogFile = Join-Path $Root "agent-killswitch.log"
$PidFile = Join-Path $Root "agent-killswitch.pid"
$Port = if ($env:KILLSWITCH_PORT) { $env:KILLSWITCH_PORT } else { 8734 }
$BindHost = if ($env:KILLSWITCH_HOST) { $env:KILLSWITCH_HOST } else { "127.0.0.1" }

function Find-Python {
    foreach ($cmd in @("python", "python3", "py")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) {
            try {
                $ver = & $cmd --version 2>&1
                if ($ver -match "Python 3") { return $cmd }
            } catch { }
        }
    }
    return $null
}

function Stop-Daemon {
    if (Test-Path $PidFile) {
        $pidValue = (Get-Content $PidFile | Select-Object -First 1).Trim()
        $proc = Get-Process -Id $pidValue -ErrorAction SilentlyContinue
        if ($proc) {
            Stop-Process -Id $pidValue -Force
            Write-Host "Stopped agent-killswitch daemon (PID $pidValue)."
        } else {
            Write-Host "PID file exists but process $pidValue is not running."
        }
        Remove-Item $PidFile -Force
    } else {
        Write-Host "No PID file found - daemon does not appear to be running."
    }
}

if ($Stop) { Stop-Daemon; exit 0 }

$python = Find-Python

if (-not $StartOnly -and -not $Foreground) {
    if (-not $python) {
        Write-Host "Python 3 not found. Trying winget..."
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            winget install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements
            $python = Find-Python
        }
        if (-not $python) {
            throw "Python 3 is required. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then re-run."
        }
    }
    Write-Host "Using $python ($(& $python --version 2>&1)). No pip packages needed (stdlib only)."
    $envFile = Join-Path $Root ".env"
    $envExample = Join-Path $Root ".env.example"
    if (-not (Test-Path $envFile) -and (Test-Path $envExample)) {
        Copy-Item $envExample $envFile
        Write-Host "Created .env from .env.example (edit it to change port/state dir/etc.)."
    }
}

if (-not $python) { throw "python not found. Run without -StartOnly to install." }

$env:PYTHONPATH = Join-Path $Root "python"

if ($Foreground) {
    Write-Host "Running daemon in foreground on ${BindHost}:${Port} (Ctrl+C to stop)..."
    & $python -m agent_killswitch
    exit $LASTEXITCODE
}

# Background start
if (Test-Path $PidFile) {
    $existing = (Get-Content $PidFile | Select-Object -First 1).Trim()
    if (Get-Process -Id $existing -ErrorAction SilentlyContinue) {
        Write-Host "agent-killswitch daemon is already running (PID $existing)."
        Write-Host "Dashboard: http://${BindHost}:${Port}/"
        exit 0
    }
}

Write-Host "Starting agent-killswitch daemon on ${BindHost}:${Port} ..."
$proc = Start-Process -FilePath $python `
    -ArgumentList "-m", "agent_killswitch" `
    -WorkingDirectory $Root `
    -RedirectStandardOutput $LogFile `
    -RedirectStandardError "$LogFile.err" `
    -WindowStyle Hidden -PassThru
Set-Content -Path $PidFile -Value $proc.Id

$up = $false
foreach ($i in 1..20) {
    try {
        $resp = Invoke-RestMethod -Uri "http://${BindHost}:${Port}/healthz" -TimeoutSec 2
        if ($resp.status -eq "ok") { $up = $true; break }
    } catch { Start-Sleep -Milliseconds 500 }
}

if ($up) {
    Write-Host "Running. Dashboard: http://${BindHost}:${Port}/"
    Write-Host "Stop an agent:  Invoke-RestMethod -Method Post http://${BindHost}:${Port}/stop"
    Write-Host "Stop the daemon: .\install.ps1 -Stop"
} else {
    throw "Daemon did not come up. Check the log: $LogFile"
}
