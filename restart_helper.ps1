# restart_helper.ps1 -- brings Rafail back up after graceful main.py shutdown.
# Spawned by self_restart.spawn_helper() as a detached process, so it survives
# main.py exiting. It NEVER kills anything itself: taskkill /T on the main.py
# tree would kill the helper too (it is a child process). It waits for main.py
# to disappear, then calls start_rafail.bat (idempotent: main.py + stealth
# overlay, no duplicates).
# NOTE: keep this file ASCII-only -- Windows PowerShell 5.1 misreads UTF-8
# without BOM as ANSI and Cyrillic text breaks the parser.
$ErrorActionPreference = "SilentlyContinue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir "restart.log"

function Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $log -Value $line -Encoding UTF8
}

Log "helper: started, waiting for main.py to exit"
$gone = $false
for ($i = 0; $i -lt 60; $i++) {
    $alive = Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -like '*main.py*' }
    if (-not $alive) { $gone = $true; break }
    Start-Sleep -Seconds 2
}
if ($gone) {
    Log "helper: main.py is gone, starting rafail"
} else {
    Log "helper: main.py still alive after 120s -- calling bat anyway (idempotent)"
}
Start-Sleep -Seconds 2
Start-Process -FilePath (Join-Path $root "start_rafail.bat") -WorkingDirectory $root -WindowStyle Hidden
Log "helper: start_rafail.bat invoked, exiting"
