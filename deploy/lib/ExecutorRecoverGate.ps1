# deploy/lib/ExecutorRecoverGate.ps1 — the sweep's reading of `mindwire executor-recover`
# (ADR-2026-10-09-23 unit 4c-3b, unit 4; thread msg-12683 Obj-24-3/5, msg-12689 Obj-27-4).
#
# The rule: any non-zero exit of executor-recover — 10 or any other value — means NO launch this
# tick, local or remote. Get-ExecutorRecoverVerdict is the one place that turns the exit code and
# the command's output into that answer and the log line. Pinned by
# tests/Test-ExecutorRecoverGate.ps1.
#
# Exit 10 carries one of exactly four stop reasons, on an output line `stop-reason=<reason>`:
#   inflight-row             — a row is still in the inflight ledger after recovery. The only
#                              values it may show are the executor name and the run id.
#   marker-absent            — the `*` marker with reason=absent (or no inflight file at all).
#   marker-corrupt           — the `*` marker with reason=corrupt, or an unreadable inflight file.
#   remote-ledger-unreadable — state/remote-dispatch-ledger.json cannot be read.
# Exit 10 with no recognised reason, and any other non-zero exit, still stop the launch; their log
# line names only the exit code (no command output is echoed, so no value can leak through it).
#
# Join with the sweep's existing launch permission is AND (Join-LaunchPermission): either one
# refusing means no launch. deploy/run-conductor-scheduled.ps1 calls Invoke-ExecutorRecoverGate once
# per tick, before its candidate loop.
#
# Off/on is read here, on the PS side, so that a broken CLI cannot stop launches on a host where
# executor_recover is off (INV-0, thread msg-13988). Both sides read the same file: the sweep passes
# its own $configPath to the CLI as --config. Only the TOML literals `true` / `false` are accepted
# (the values the Python loader turns into a bool); any other value is refused here instead of being
# read as off. If the PS side reads on but the CLI answers not_configured (the two readings differ),
# that is a stop (reason=config-mismatch), never a launch (msg-13988 Einstein advisory 1).
# Pinned by tests/Test-ExecutorRecoverGate.ps1.

$script:ExecutorRecoverStopReasons = @('inflight-row', 'marker-absent', 'marker-corrupt', 'remote-ledger-unreadable')

function Get-ExecutorRecoverStopReasons { return , @($script:ExecutorRecoverStopReasons) }

function Get-ExecutorRecoverVerdict {
    param([int]$ExitCode, [string[]]$Output = @())
    if ($ExitCode -eq 0) { return [pscustomobject]@{ Allowed = $true; Reason = $null; LogLine = $null } }
    if ($ExitCode -eq 10) {
        foreach ($line in $Output) {
            if ($line -cmatch '^stop-reason=(?<r>[a-z-]+)(?<rest>.*)$' -and $script:ExecutorRecoverStopReasons -ccontains $Matches.r) {
                $reason = $Matches.r
                $rest = $Matches.rest
                $log = "executor-recover-stop reason=$reason"
                if ($reason -eq 'inflight-row') {
                    $exe = if ($rest -cmatch '(?:^|\s)executor=(?<e>[A-Za-z0-9._-]+)(?:\s|$)') { $Matches.e } else { '?' }
                    $run = if ($rest -cmatch '(?:^|\s)run_id=(?<i>[A-Za-z0-9._:-]+)(?:\s|$)') { $Matches.i } else { '?' }
                    $log = "$log executor=$exe run_id=$run"
                }
                return [pscustomobject]@{ Allowed = $false; Reason = $reason; LogLine = $log }
            }
        }
        return [pscustomobject]@{ Allowed = $false; Reason = $null; LogLine = "executor-recover-stop exit=10 reason=unrecognised" }
    }
    return [pscustomobject]@{ Allowed = $false; Reason = $null; LogLine = "executor-recover-stop exit=$ExitCode" }
}

function Join-LaunchPermission {
    param([bool]$ExistingAllowed, $Verdict)
    return ($ExistingAllowed -and [bool]$Verdict.Allowed)
}

# [executor_pool].executor_recover from the mindwire.toml at $ConfigPath. $false when the file or
# the key is absent. Throws on a value other than the literals true/false, or on the key written
# outside an [executor_pool] table header (a dotted key the line reader would otherwise miss).
function Get-ExecutorRecoverEnabled {
    param([string]$ConfigPath)
    if (-not $ConfigPath -or -not (Test-Path -LiteralPath $ConfigPath)) { return $false }
    $section = ''
    $enabled = $false
    foreach ($line in [System.IO.File]::ReadAllLines($ConfigPath)) {
        if ($line -match '^\s*\[([^\]]+)\]\s*(#.*)?$') { $section = $Matches[1].Trim(); continue }
        if ($line -notmatch 'executor_recover') { continue }
        if ($line -match '^\s*#') { continue }
        if ($section -ne 'executor_pool' -or $line -notmatch '^\s*executor_recover\s*=') {
            throw "executor_recover in $ConfigPath is not a plain key of the [executor_pool] table; fix the config by hand."
        }
        if ($line -cmatch '^\s*executor_recover\s*=\s*(true|false)\s*(#.*)?$') { $enabled = ($Matches[1] -ceq 'true') }
        else { throw "[executor_pool].executor_recover in $ConfigPath is not the literal true or false; fix the config by hand." }
    }
    return $enabled
}

# One tick's executor-recover gate. Off: the CLI is not run and the launch is allowed (Called=$false).
# On, or an unreadable setting: anything but a clean exit 0 stops the launch. $Invoke is
# { param($arguments, $timeoutSeconds, $label) } returning Invoke-BoundedUvProbe's result shape.
function Invoke-ExecutorRecoverGate {
    param(
        [string]$ConfigPath,
        [Parameter(Mandatory)][string]$StateDir,
        [int]$TimeoutSeconds = 60,
        [Parameter(Mandatory)][scriptblock]$Invoke
    )
    try { $on = Get-ExecutorRecoverEnabled -ConfigPath $ConfigPath }
    catch {
        return [pscustomobject]@{ Allowed = $false; Reason = 'config-unreadable'; Called = $false
            LogLine = 'executor-recover-stop reason=config-unreadable' }
    }
    if (-not $on) { return [pscustomobject]@{ Allowed = $true; Reason = $null; Called = $false; LogLine = $null } }
    $cliArgs = @('-m', 'spirrow_mindwire.cli', 'executor-recover', '--state-dir', $StateDir)
    if ($ConfigPath) { $cliArgs += @('--config', $ConfigPath) }
    $r = & $Invoke $cliArgs $TimeoutSeconds 'executor-recover'
    if ($null -eq $r -or $r.timedOut -or $r.error -or $null -eq $r.code) {
        return [pscustomobject]@{ Allowed = $false; Reason = 'probe-failed'; Called = $true
            LogLine = 'executor-recover-stop reason=probe-failed' }
    }
    $out = @("$($r.stdout)" -split "`r?`n")
    if ([int]$r.code -eq 0 -and ($out -match 'not_configured')) {
        return [pscustomobject]@{ Allowed = $false; Reason = 'config-mismatch'; Called = $true
            LogLine = 'executor-recover-stop reason=config-mismatch' }
    }
    $v = Get-ExecutorRecoverVerdict -ExitCode ([int]$r.code) -Output $out
    $v | Add-Member -NotePropertyName Called -NotePropertyValue $true
    return $v
}
