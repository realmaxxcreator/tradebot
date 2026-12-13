# Tradebot one-time setup for Windows (PowerShell 5.1 or 7).
# Needs Docker Desktop installed and running. Run from the tradebot folder:
#   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
# Safe to run again: existing passwords in .env are kept, finished steps are repeated harmlessly.

# 'Continue', not 'Stop': Windows PowerShell 5.1 turns a native program's stderr into a terminating
# error when it is redirected. Every docker call below checks $LASTEXITCODE instead.
$ErrorActionPreference = 'Continue'
Set-Location (Split-Path -Parent $PSScriptRoot)

function Step($text) { Write-Host ""; Write-Host "==> $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host ""; Write-Host "SETUP STOPPED: $text" -ForegroundColor Red; exit 1 }
function Run-Docker([string[]]$argList, [string]$what) {
    & docker @argList
    if ($LASTEXITCODE -ne 0) { Fail "$what failed. Send a screenshot of the lines above to Claude." }
}
function New-Secret([int]$length = 32) {
    # letters and digits only: the database password is used inside a connection URL
    $chars = 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    $bytes = New-Object byte[] $length
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
}

# 1. Docker -------------------------------------------------------------------
Step "Checking Docker"
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail "Docker is not installed. Install Docker Desktop (docker.com/products/docker-desktop), restart the PC, open Docker Desktop, then run this again."
}
& docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Fail "Docker Desktop is not running. Open Docker Desktop, wait until it says 'Engine running', then run this again."
}
Write-Host "Docker is running."

# 2. .env with strong passwords -------------------------------------------------
Step "Creating .env with strong passwords"
if (-not (Test-Path .env)) { Copy-Item .env.example .env -ErrorAction Stop }
try { $lines = [System.IO.File]::ReadAllLines((Join-Path (Get-Location) '.env')) } catch { Fail "Could not read .env: $_" }
$dashboardPassword = $null
$out = foreach ($line in $lines) {
    if ($line -match '^(TB_DB_PASSWORD|TB_DASHBOARD_PASSWORD|TB_BACKUP_PASSPHRASE)=(.*)$') {
        $key = $Matches[1]; $value = $Matches[2]
        if ($value -match '^change-me' -or $value.Trim() -eq '') {
            $value = New-Secret 32
            "$key=$value"
        } else { $line; $value = ($value -split '\s+#')[0].Trim() }
        if ($key -eq 'TB_DASHBOARD_PASSWORD') { $dashboardPassword = $value }
    } else { $line }
}
try { [System.IO.File]::WriteAllLines((Join-Path (Get-Location) '.env'), [string[]]$out, (New-Object System.Text.UTF8Encoding $false)) } catch { Fail "Could not write .env: $_" }
Write-Host ".env is ready (passwords are kept on this PC only)."

# 3. Database -------------------------------------------------------------------
Step "Starting the database (the first run downloads and builds images: 5-15 minutes)"
Run-Docker @('compose', 'up', '-d', 'db') 'Starting the database'
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    & docker compose exec -T db pg_isready -U tradebot *> $null
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 2
}
if (-not $ready) { Fail "The database did not start within 2 minutes." }
Run-Docker @('compose', 'run', '--rm', 'cli', 'migrate') 'Creating the database tables'

# 4. Market data ------------------------------------------------------------------
Step "Downloading 1 year of BTC and ETH candles from Binance (can take a while)"
Run-Docker @('compose', 'run', '--rm', 'cli', 'download') 'Downloading market data'
Run-Docker @('compose', 'run', '--rm', 'cli', 'quality') 'Checking data quality'

# 5. Start everything ---------------------------------------------------------------
Step "Starting the paper trader, collector, watchdog, dashboard and backups"
Run-Docker @('compose', 'up', '-d', '--build') 'Starting the services'
Start-Sleep -Seconds 15
& docker compose ps

# 6. Phone access through Tailscale (optional) --------------------------------------
$phoneLink = $null
if (Get-Command tailscale -ErrorAction SilentlyContinue) {
    Step "Sharing the dashboard with your own devices through Tailscale"
    # run in a job with a time limit: if HTTPS is not enabled yet, 'tailscale serve' waits for it
    $job = Start-Job { tailscale serve --bg 8501 2>&1 | Out-String }
    if (Wait-Job $job -Timeout 25) {
        Receive-Job $job | Write-Host
        $status = (& tailscale serve status 2>&1) -join "`n"
        if ($status -match '(https://\S+\.ts\.net)') { $phoneLink = $Matches[1] }
    } else {
        Stop-Job $job
        Write-Host "Tailscale is waiting for HTTPS: turn on MagicDNS and HTTPS at login.tailscale.com/admin/dns, then run: tailscale serve --bg 8501" -ForegroundColor Yellow
    }
    Remove-Job $job -Force
}

# Done ------------------------------------------------------------------------------
Write-Host ""
Write-Host "=============================================================" -ForegroundColor Green
Write-Host " TRADEBOT IS RUNNING (paper mode: simulated trades, no money)" -ForegroundColor Green
Write-Host "=============================================================" -ForegroundColor Green
Write-Host " Dashboard on this PC : http://localhost:8501"
if ($phoneLink) { Write-Host " Dashboard on phone   : $phoneLink  (Tailscale on)" }
Write-Host " Dashboard password   : $dashboardPassword"
Write-Host "   (also saved in .env - put it in your password manager)"
Write-Host ""
Write-Host " Commands (run inside this folder):"
Write-Host "   .\cli status        health and open positions"
Write-Host "   .\cli research      strategy research report -> reports\"
Write-Host "   .\cli alert-test    test Telegram alerts (after filling .env)"
Write-Host "   .\cli kill          stop new trades     .\cli emergency   stop and close all"
Write-Host ""
