# Pins deploy/lib/ExecutorRecoverGate.ps1 (ADR-2026-10-09-23 4c-3b unit 4): every non-zero exit of
# executor-recover stops the launch, the four stop-reason wordings, inflight-row shows only the
# executor name and run id, and the join with the existing launch permission is AND.
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/ExecutorRecoverGate.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

$reasons = Get-ExecutorRecoverStopReasons
Check 'exactly the four stop reasons' (($reasons -join ',') -eq 'inflight-row,marker-absent,marker-corrupt,remote-ledger-unreadable') ($reasons -join ',')

$ok = Get-ExecutorRecoverVerdict -ExitCode 0
Check 'exit 0 allows the launch' ($ok.Allowed -and $null -eq $ok.LogLine)

foreach ($code in @(10, 1, 2, -1, 255)) {
    $v = Get-ExecutorRecoverVerdict -ExitCode $code -Output @('stop-reason=marker-absent')
    Check "exit $code stops the launch" (-not $v.Allowed)
}

foreach ($r in @('marker-absent', 'marker-corrupt', 'remote-ledger-unreadable')) {
    $v = Get-ExecutorRecoverVerdict -ExitCode 10 -Output @('noise', "stop-reason=$r")
    Check "exit 10 $r is read with its exact wording" ($v.Reason -eq $r -and $v.LogLine -eq "executor-recover-stop reason=$r") $v.LogLine
}

$v = Get-ExecutorRecoverVerdict -ExitCode 10 -Output @('stop-reason=inflight-row executor=sg-proof-dev-01 run_id=r-42 url=https://secret.example token=abc')
Check 'inflight-row shows only executor and run id' ($v.LogLine -eq 'executor-recover-stop reason=inflight-row executor=sg-proof-dev-01 run_id=r-42') $v.LogLine
Check 'inflight-row log carries no other value' (-not ($v.LogLine -match 'secret|token|url'))

$v = Get-ExecutorRecoverVerdict -ExitCode 10 -Output @('stop-reason=Marker-Absent', 'stop-reason=other')
Check 'exit 10 with no recognised reason still stops' ((-not $v.Allowed) -and $null -eq $v.Reason -and $v.LogLine -eq 'executor-recover-stop exit=10 reason=unrecognised') $v.LogLine

$v = Get-ExecutorRecoverVerdict -ExitCode 3 -Output @('stop-reason=marker-absent https://secret.example')
Check 'other non-zero exit logs only the exit code' ($v.LogLine -eq 'executor-recover-stop exit=3' -and $null -eq $v.Reason) $v.LogLine

$stop = Get-ExecutorRecoverVerdict -ExitCode 10 -Output @('stop-reason=marker-corrupt')
Check 'AND: both allow -> launch' (Join-LaunchPermission -ExistingAllowed $true -Verdict $ok)
Check 'AND: recover stops -> no launch' (-not (Join-LaunchPermission -ExistingAllowed $true -Verdict $stop))
Check 'AND: existing refuses -> no launch' (-not (Join-LaunchPermission -ExistingAllowed $false -Verdict $ok))
Check 'AND: both refuse -> no launch' (-not (Join-LaunchPermission -ExistingAllowed $false -Verdict $stop))

if ($script:failures -gt 0) { Write-Host "FAILED: $($script:failures)"; exit 1 }
Write-Host "Test-ExecutorRecoverGate: all passed"
