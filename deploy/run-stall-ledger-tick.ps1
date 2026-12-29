#!/usr/bin/env pwsh
# deploy/run-stall-ledger-tick.ps1 — the scheduled call site of the stall-ledger tick (D-16c C1).
#
# Spec: T-stalled-pr-has-no-detector msg-5744 §3 (C1) / msg-5746. Registered with Task Scheduler by
# deploy/Register-StallLedgerTask.ps1, which sets the heartbeat interval H and the kill limit
# T_LOCK_STALE; both values live in src/spirrow_mindwire/stall_ledger/timing.py and a test pins the
# two files together.
#
# One run = one heartbeat: `scripts/stall_ledger_tick.py` takes the ledger lock, evaluates, writes
# the store and prints JSON lines. This wrapper only decides where those lines go:
#   <data_dir>/logs/stall-ledger-YYYY-MM-DD.jsonl   stdout, one JSON object per line (append)
#   <data_dir>/logs/stall-ledger-YYYY-MM-DD.err.log stderr (append), kept out of the JSONL file
#
# Stop notices (T-unified-stop-watchdog): the tick itself sends them to the Discord webhook
# (MINDWIRE_NOTIFY_DISCORD_WEBHOOK, through MINDWIRE_NOTIFY_PROXY) according to MINDWIRE_STALL_NOTIFY
# (off / shadow / on; unset = shadow, which only logs `notify_shadow` lines). This wrapper adds the
# whole loop to the watch: every project and repository of `<data_dir>/config/sweep.json`, the
# conductor's last finished tick (`<data_dir>/logs/conductor-*.log`) and the weekly reboot's
# planned-stop marker. A tick that cannot evaluate still writes its `heartbeat` line with
# `evaluated=false`, and a source it cannot read is itself noticed after an hour.
#
# Overlap needs no handling here: the task is MultipleInstancesPolicy=IgnoreNew, and the ledger's
# own OS lock makes a second concurrent tick log `tick_skipped=locked` and exit.

param(
    # owner/name, repeatable. Each becomes one `--repo`.
    [string[]]$Repo = @(),
    # chatroom project, repeatable. Each becomes one `--project`.
    [string[]]$Project = @()
)

$ErrorActionPreference = 'Stop'

# `pwsh -File` hands a comma list over as ONE string, so split it here.
$Repo = @($Repo | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$Project = @($Project | ForEach-Object { $_ -split ',' } | Where-Object { $_ })

$repoRoot = Split-Path -Parent $PSScriptRoot
$dataDir = if ($env:MINDWIRE_PATHS__DATA_DIR) { $env:MINDWIRE_PATHS__DATA_DIR } else { Join-Path $HOME "spirrow-mindwire-data" }
$logDir = Join-Path $dataDir "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$day = (Get-Date).ToUniversalTime().ToString('yyyy-MM-dd')
$outLog = Join-Path $logDir "stall-ledger-$day.jsonl"
$errLog = Join-Path $logDir "stall-ledger-$day.err.log"

# GitHub identity (T-stalled-pr-has-no-detector msg-6415 Q1). The tick reads GitHub with the token
# in MINDWIRE_STALL_LEDGER_GITHUB_TOKEN (the implementer PAT, read-only use; never the naysayer
# token), handed to the child process ONLY, as MINDWIRE_GITHUB_TOKEN. It is a dedicated variable so
# that setting it does not also reach the conductor, and the wrapper drops any inherited
# MINDWIRE_GITHUB_TOKEN / GITHUB_TOKEN so the ledger never reads under an identity nobody chose for
# it. Unset or blank: the child gets no token and the github source reports `auth_missing` on the
# heartbeat (loud), instead of reading unauthenticated into the per-IP rate limit (msg-6414).
Remove-Item Env:MINDWIRE_GITHUB_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:GITHUB_TOKEN -ErrorAction SilentlyContinue
if ($env:MINDWIRE_STALL_LEDGER_GITHUB_TOKEN -and $env:MINDWIRE_STALL_LEDGER_GITHUB_TOKEN.Trim()) {
    $env:MINDWIRE_GITHUB_TOKEN = $env:MINDWIRE_STALL_LEDGER_GITHUB_TOKEN
}

# The daemon's Python (T-daemon-venv-editable-install-points-at-slot r14): venv-selecting variables
# removed from this process, then the tick runs from the checked `.venv` python.exe through
# Start-DaemonPython (lock -> no update marker -> readiness check -> start), never `uv run`, which
# could choose and sync an environment on its own. A refused start writes one JSON line saying why
# to the JSONL log and exits 3, so a stopped tick is visible where the heartbeats are read.
. (Join-Path $PSScriptRoot 'DaemonPython.ps1')
$daemonLayout = Get-DaemonLayout -CheckoutRoot $repoRoot -DataDir $dataDir
Remove-DaemonVenvEnv -VenvRoot $daemonLayout.Venv

$tickArgs = @((Join-Path $repoRoot 'scripts/stall_ledger_tick.py'), '--data-dir', $dataDir)
foreach ($r in $Repo) { $tickArgs += @('--repo', $r) }
foreach ($p in $Project) { $tickArgs += @('--project', $p) }
$sweepJson = Join-Path $dataDir "config\sweep.json"
$tickArgs += @('--sweep-json', $sweepJson, '--conductor-log-dir', $logDir)
# The weekly reboot (~\ops\weekly-reboot) disables the conductor task on Sundays and leaves this
# marker while it does. MINDWIRE_PLANNED_STOP_MARKER overrides the path.
$plannedStop = if ($env:MINDWIRE_PLANNED_STOP_MARKER) { $env:MINDWIRE_PLANNED_STOP_MARKER } else { Join-Path $HOME "ops\weekly-reboot\conductor-stopped.txt" }
$tickArgs += @('--planned-stop-marker', $plannedStop)

# Between T_TICK_MAX (10 min, stall_ledger/timing.py) and the launcher's kill (T_LOCK_STALE 14 min
# minus its 30 s margin, deploy/Register-StallLedgerTask.ps1); those stay the outer backstops.
$tickTimeoutSeconds = 720
$r = Invoke-DaemonPythonBounded -Layout $daemonLayout -Arguments $tickArgs -TimeoutSeconds $tickTimeoutSeconds `
    -Label 'stall-ledger-tick' -WorkingDirectory $repoRoot -LockTimeoutMs 60000
$utf8 = New-Object System.Text.UTF8Encoding($false)
if ($r.stdout) { [System.IO.File]::AppendAllText($outLog, $r.stdout, $utf8) }
if ($r.stderr) { [System.IO.File]::AppendAllText($errLog, $r.stderr, $utf8) }
if (-not $r.ok) {
    # Gate PR-b r1 #8: a tick that started (it has a pid) and then timed out or failed is not
    # reported as one that never ran.
    $started = $null -ne $r.pid
    $line = [ordered]@{
        kind = $(if ($started) { 'tick_started_not_ok' } else { 'tick_not_run' }); started = $started; pid = $r.pid
        at = (Get-Date).ToUniversalTime().ToString('o')
        status = "$($r.status)"; timed_out = [bool]$r.timedOut; reason = "$($r.error)"
    } | ConvertTo-Json -Compress
    [System.IO.File]::AppendAllText($outLog, $line + "`n", $utf8)
    exit 3
}
exit $r.code
