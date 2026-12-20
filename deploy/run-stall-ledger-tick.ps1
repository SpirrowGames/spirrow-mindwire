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
# T-daemon-venv-editable-install-points-at-slot r14: the tick is a daemon Python like the conductor.
# Drop the venv-selecting environment first, then start it only through Start-DaemonPython (lock ->
# no update marker -> Test-DaemonImportReady -> the checked .venv python.exe). It used to be
# `uv run python ...`, which re-synced the daemon venv as a side effect (2026-12-14 00:42:26Z).
. (Join-Path $PSScriptRoot 'DaemonPython.ps1')
$layout = Get-DaemonLayout -CheckoutRoot $repoRoot -DataDir $dataDir
Remove-DaemonVenvEnv -VenvRoot $layout.Venv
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

$tickArgs = @((Join-Path $repoRoot 'scripts/stall_ledger_tick.py'), '--data-dir', $dataDir)
foreach ($r in $Repo) { $tickArgs += @('--repo', $r) }
foreach ($p in $Project) { $tickArgs += @('--project', $p) }
$sweepJson = Join-Path $dataDir "config\sweep.json"
$tickArgs += @('--sweep-json', $sweepJson, '--conductor-log-dir', $logDir)
# The weekly reboot (~\ops\weekly-reboot) disables the conductor task on Sundays and leaves this
# marker while it does. MINDWIRE_PLANNED_STOP_MARKER overrides the path.
$plannedStop = if ($env:MINDWIRE_PLANNED_STOP_MARKER) { $env:MINDWIRE_PLANNED_STOP_MARKER } else { Join-Path $HOME "ops\weekly-reboot\conductor-stopped.txt" }
$tickArgs += @('--planned-stop-marker', $plannedStop)

# Not started (lock busy past the wait, update marker, failed check): one line to the err log and
# exit 16, the same code run-conductor.ps1 uses. A busy lock (a deploy in progress) costs one
# heartbeat; the next one runs. The update marker stays until a person recovers it, and the
# deploy-health notice (run-conductor-scheduled.ps1) is the alert for it.
$launch = Start-DaemonPython -Layout $layout -Arguments $tickArgs -WorkingDirectory $repoRoot
$stamp = (Get-Date).ToUniversalTime().ToString('o')
if ($launch.Status -ne 'started') {
    $why = if ($launch.Check -and $launch.Check.Reason) { " reason=$($launch.Check.Stage): $($launch.Check.Reason)" } elseif ($launch.Error) { " reason=$($launch.Error)" } else { '' }
    Add-Content -LiteralPath $errLog -Value "$stamp stall_ledger.launch_refused status=$($launch.Status)$why" -Encoding utf8
    exit 16
}
# The task's own limit (T_LOCK_STALE, Register-StallLedgerTask.ps1) bounds this wait.
$launch.Process.WaitForExit()
$code = $launch.Process.ExitCode
# A descendant still holding the pipe must not hang the heartbeat: read what has arrived.
foreach ($pair in @(@($launch.StdoutTask, $outLog), @($launch.StderrTask, $errLog))) {
    if ($pair[0].Wait(15000)) {
        $text = [string]$pair[0].Result
        if ($text) { Add-Content -LiteralPath $pair[1] -Value $text.TrimEnd("`r", "`n") -Encoding utf8 }
    }
    else { Add-Content -LiteralPath $errLog -Value "$stamp stall_ledger.output_unread path=$($pair[1])" -Encoding utf8 }
}
exit $code
