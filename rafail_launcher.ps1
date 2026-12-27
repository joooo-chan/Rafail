# Rafail launcher: start main.py + overlay, restarting any process whose code
# on disk is newer than the process (i.e. running stale code). Idempotent for
# fresh processes. Writes diagnostics to logs\launcher.log.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $root 'logs'
$log = Join-Path $logDir 'launcher.log'

if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

function Log([string]$m) {
    Add-Content -Path $log -Value ('[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '] ' + $m) -Encoding UTF8
}

Log '===== launcher start ====='

if (-not (Test-Path $py)) {
    Log "[ERROR] python venv not found: $py"
    Write-Output "Python venv not found: $py"
    exit 1
}

# Project source .py files (skip .venv, tests, __pycache__).
$srcs = Get-ChildItem -Path $root -Recurse -Filter *.py -ErrorAction SilentlyContinue |
    Where-Object {
        $_.FullName -notlike '*\.venv\*' -and
        $_.FullName -notlike '*\__pycache__\*' -and
        $_.FullName -notlike '*\tests\*'
    }

# Overlay (ui/stealth_overlay.py) imports ui/*, llm_providers, settings.
$overlaySrcs = $srcs | Where-Object {
    $_.FullName -like '*\ui\*' -or
    $_.FullName -like '*\llm_providers.py' -or
    $_.FullName -like '*\settings.py'
}
$newestOverlay = ($overlaySrcs | Measure-Object -Property LastWriteTime -Maximum).Maximum

# main.py depends on everything except the standalone overlay UI (ui/*).
$mainSrcs = $srcs | Where-Object { $_.FullName -notlike '*\ui\*' }
$newestMain = ($mainSrcs | Measure-Object -Property LastWriteTime -Maximum).Maximum

function Get-RafailProcs {
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
        Where-Object {
            $c = $_.CommandLine
            if (-not $c) { return $false }
            ($c -like '*\rafail\*') -or ($c -like '*main.py*') -or ($c -like '*stealth_overlay*')
        }
}

function Is-Stale($proc, $newest, [double]$tol = 3.0) {
    if (-not $newest) { return $false }
    # compare in UTC to avoid local/UTC offset confusion (CreationDate is WMI UTC)
    return ($newest.ToUniversalTime() -gt $proc.CreationDate.ToUniversalTime().AddSeconds($tol))
}

$mainFresh = $false
$overlayFresh = $false
$killed = 0
foreach ($p in (Get-RafailProcs)) {
    $c = $p.CommandLine
    $isMain = ($c -like '*main.py*') -and ($c -notlike '*stealth_overlay*')
    $isOverlay = $c -like '*stealth_overlay*'
    if ($isMain -and (Is-Stale $p $newestMain)) {
        Log "restart: killing stale main.py PID $($p.ProcessId) (source newer than process)"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        $killed++
    } elseif ($isOverlay -and (Is-Stale $p $newestOverlay)) {
        Log "restart: killing stale overlay PID $($p.ProcessId) (source newer than process)"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        $killed++
    } elseif ($isMain) {
        $mainFresh = $true
    } elseif ($isOverlay) {
        $overlayFresh = $true
    }
}

if ($killed -gt 0) {
    Start-Sleep -Seconds 2   # let killed processes release the relay port / files
}

if (-not $mainFresh) {
    Log 'rafail: starting main.py'
    Start-Process -FilePath $py -ArgumentList @('-u', 'main.py') -WorkingDirectory $root -WindowStyle Hidden | Out-Null
    Start-Sleep -Seconds 4
    $mainFresh = @(Get-RafailProcs | Where-Object {
        $_.CommandLine -like '*main.py*' -and $_.CommandLine -notlike '*stealth_overlay*'
    }).Count -gt 0
    if (-not $mainFresh) {
        Log 'rafail: FAILED to stay running (see logs\rafail.log, logs\crash.log)'
    } else {
        Log 'rafail: running'
    }
} else {
    Log 'rafail: already running (fresh)'
}

if (-not $overlayFresh) {
    Start-Sleep -Seconds 1
    Log 'overlay: starting ui.stealth_overlay'
    Start-Process -FilePath $py -ArgumentList @('-u', '-m', 'ui.stealth_overlay') -WorkingDirectory $root -WindowStyle Hidden | Out-Null
    Start-Sleep -Seconds 2
    $overlayFresh = @(Get-RafailProcs | Where-Object {
        $_.CommandLine -like '*stealth_overlay*'
    }).Count -gt 0
    if (-not $overlayFresh) {
        Log 'overlay: FAILED to start'
    } else {
        Log 'overlay: running'
    }
} else {
    Log 'overlay: already running (fresh)'
}

if ($mainFresh) {
    Write-Output 'Rafael started. Logs: logs\rafail.log'
    exit 0
} else {
    Write-Output 'Failed to start Rafael (main.py). See logs\launcher.log, logs\rafail.log, logs\crash.log'
    exit 2
}
