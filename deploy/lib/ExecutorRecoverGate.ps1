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
# refusing means no launch. Not wired into deploy/run-conductor-scheduled.ps1 yet.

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
