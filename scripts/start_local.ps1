<#
.SYNOPSIS
  Start Vixen on this PC with one command: Postgres and Redis in Docker, the
  latest schema, then the bot in the background with no window.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\start_local.ps1
  powershell -ExecutionPolicy Bypass -File scripts\start_local.ps1 -Stop
  powershell -ExecutionPolicy Bypass -File scripts\start_local.ps1 -Restart

.NOTES
  - Needs Docker Desktop running. The first run creates .venv and installs Vixen.
  - The bot runs under `gpuq cpu` when gpuq is installed, so it yields CPU to
    games. -NoGpuq skips that.
  - Logs: logs\vixen.log. PID: logs\vixen.pid. Health: python scripts\health.py
  - Only one Vixen may run per token. Stop any other copy (another PC, a VPS) first.
#>
param(
    [switch]$Stop,
    [switch]$Restart,
    [switch]$NoGpuq
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Logs = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force $Logs | Out-Null
$PidFile = Join-Path $Logs 'vixen.pid'

function Stop-Vixen {
    if (Test-Path $PidFile) {
        $procId = [int](Get-Content $PidFile)
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p) {
            Stop-Process -Id $procId -Confirm:$false
            Write-Output "Stopped Vixen (pid $procId)."
        }
        Remove-Item $PidFile -Confirm:$false
    } else {
        Write-Output 'Vixen is not running (no pid file).'
    }
}

if ($Stop) { Stop-Vixen; exit 0 }
if ($Restart) { Stop-Vixen }

if (Test-Path $PidFile) {
    $procId = [int](Get-Content $PidFile)
    if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
        Write-Output "Vixen is already running (pid $procId). Use -Restart."
        exit 0
    }
}

# 1. Database services.
docker info *> $null
if ($LASTEXITCODE -ne 0) { throw 'Docker is not running. Start Docker Desktop and try again.' }
docker compose up -d | Out-Null
Write-Output 'Waiting for Postgres and Redis...'
$deadline = (Get-Date).AddSeconds(90)
do {
    Start-Sleep -Seconds 2
    $pg = docker inspect -f '{{.State.Health.Status}}' vixen-postgres 2>$null
    $rd = docker inspect -f '{{.State.Health.Status}}' vixen-redis 2>$null
} until (($pg -eq 'healthy' -and $rd -eq 'healthy') -or (Get-Date) -gt $deadline)
if ($pg -ne 'healthy' -or $rd -ne 'healthy') { throw "Services not healthy (postgres=$pg redis=$rd)." }

# 2. Python environment.
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$PyW = Join-Path $Root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $Py)) {
    Write-Output 'Creating .venv and installing Vixen (first run only)...'
    python -m venv .venv
    & $Py -m pip install --quiet --upgrade pip
    & $Py -m pip install --quiet -e .
}

# 3. Schema.
& $Py -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'alembic upgrade failed.' }

# 4. The bot, with no window. Output goes to logs\vixen.log.
$log = Join-Path $Logs 'vixen.log'
$gpuq = Get-Command gpuq -ErrorAction SilentlyContinue
if ($gpuq -and -not $NoGpuq) {
    $exe = $gpuq.Source
    $argList = @('cpu', '--name', 'vixen', '--cwd', $Root, '--', $Py, '-m', 'vixen')
} else {
    $exe = $PyW
    $argList = @('-m', 'vixen')
}
# Windows PowerShell 5.1 joins -ArgumentList with spaces and no quotes, so a path
# with a space in it (Github Stuff) arrives as two words. Quote those ourselves.
$argLine = ($argList | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
$proc = Start-Process -FilePath $exe -ArgumentList $argLine -WorkingDirectory $Root `
    -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru
Set-Content -Path $PidFile -Value $proc.Id -Encoding ascii
Write-Output "Vixen started (pid $($proc.Id)). Logs: $log"
Write-Output 'Check it with: .venv\Scripts\python.exe scripts\health.py'
