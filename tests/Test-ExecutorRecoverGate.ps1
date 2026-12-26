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

# --- Invoke-ExecutorRecoverGate: PS reads off/on; off never runs the CLI (msg-13988) -----------
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("erg-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $cfg = Join-Path $tmp 'mindwire.toml'
    $calls = [System.Collections.ArrayList]::new()
    $fake = { param($code, $stdout) { param($a, $t, $l) $null = $calls.Add(@($a)); @{ code = $code; stdout = $stdout; timedOut = $false; error = $null } }.GetNewClosure() }

    foreach ($case in @(
            @{ n = 'no config file'; body = $null },
            @{ n = 'no key'; body = "[executor_pool]`nmagickit_url = `"http://x`"`n" },
            @{ n = 'key false'; body = "[executor_pool]`nexecutor_recover = false # off`n" },
            @{ n = 'inline comment names the key'; body = "schema_version = 1 # executor_recover remains disabled`n" },
            @{ n = 'string value names the key'; body = "[executor_pool]`nnote = `"executor_recover = true`"`n" },
            @{ n = 'multi-line string names the key'; body = "note = `"`"`"`nexecutor_recover = true`n`"`"`"`n[executor_pool]`nmagickit_url = `"http://x`"`n" },
            @{ n = 'key in another table'; body = "[executors.x]`nexecutor_recover = true`n" })) {
        if ($null -eq $case.body) { Remove-Item -LiteralPath $cfg -ErrorAction SilentlyContinue } else { Set-Content -LiteralPath $cfg -Value $case.body -NoNewline }
        $calls.Clear()
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 10 'stop-reason=marker-absent')
        Check "OFF ($($case.n)): CLI not called" ($calls.Count -eq 0 -and -not $g.Called)
        Check "OFF ($($case.n)): launch allowed" ($g.Allowed -and (Join-LaunchPermission -ExistingAllowed $true -Verdict $g))
    }

    Set-Content -LiteralPath $cfg -Value "[executor_pool]`nexecutor_recover = true`n" -NoNewline
    $calls.Clear()
    $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 0 '')
    Check 'ON exit 0: CLI called once, launch allowed' ($calls.Count -eq 1 -and $g.Called -and $g.Allowed)
    $argv = $calls[0] -join ' '
    Check 'ON: CLI reads the same config file' ($argv -like "*executor-recover --state-dir $tmp --config $cfg*") $argv

    $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 10 'stop-reason=inflight-row executor=sg-proof-dev-01 run_id=run-1')
    Check 'ON exit 10: no launch' ((-not (Join-LaunchPermission -ExistingAllowed $true -Verdict $g)) -and $g.LogLine -eq 'executor-recover-stop reason=inflight-row executor=sg-proof-dev-01 run_id=run-1') $g.LogLine
    foreach ($code in @(1, 2, -1)) {
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake $code 'boom')
        Check "ON exit ${code}: no launch" (-not (Join-LaunchPermission -ExistingAllowed $true -Verdict $g)) $g.LogLine
    }
    $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke { param($a, $t, $l) @{ code = $null; stdout = ''; timedOut = $true; error = $null } }
    Check 'ON timed out: no launch' ((-not $g.Allowed) -and $g.Reason -eq 'probe-failed')
    $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 0 '{"status": "not_configured"}')
    Check 'ON but CLI reads off (not_configured): no launch' ((-not $g.Allowed) -and $g.Reason -eq 'config-mismatch') $g.LogLine

    foreach ($bad in @("[executor_pool]`nexecutor_recover = `"true`"`n", "[executor_pool]`nexecutor_recover = True`n")) {
        Set-Content -LiteralPath $cfg -Value $bad -NoNewline
        $calls.Clear()
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 0 '')
        Check "unreadable setting is a stop, not off: $($bad.Trim() -replace "`n", ' / ')" ((-not $g.Allowed) -and $g.Reason -eq 'config-unreadable' -and $calls.Count -eq 0)
    }

    # PR-gate round 1, obj 2: spellings this reader does not decode defer to the Python loader.
    foreach ($amb in @("[executor_pool]`n`"executor\u005frecover`" = true`n", "executor_pool.executor_recover = true`n",
            "executor_pool = { executor_recover = true }`n", "[`"executor_pool`"]`nexecutor_recover = true`n",
            "[executor_pool]`n'executor_recover' = true`n")) {
        Set-Content -LiteralPath $cfg -Value $amb -NoNewline
        Check "ambiguous reads as ambiguous: $($amb.Trim() -replace "`n", ' / ')" ((Get-ExecutorRecoverSetting -ConfigPath $cfg) -eq 'ambiguous')
        $calls.Clear()
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 10 'stop-reason=marker-absent')
        Check "ambiguous runs the CLI and its exit 10 stops: $($amb.Trim() -replace "`n", ' / ')" ($calls.Count -eq 1 -and -not $g.Allowed)
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 3 'boom')
        Check "ambiguous with a failing CLI stops" (-not $g.Allowed)
        $g = Invoke-ExecutorRecoverGate -ConfigPath $cfg -StateDir $tmp -Invoke (& $fake 0 '{"status": "not_configured"}')
        Check "ambiguous and Python reads off: launch allowed" ($g.Allowed -and $g.Called)
    }
}
finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }

if ($script:failures -gt 0) { Write-Host "FAILED: $($script:failures)"; exit 1 }
Write-Host "Test-ExecutorRecoverGate: all passed"
