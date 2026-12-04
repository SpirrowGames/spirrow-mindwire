# wip_gc wiring (T-unified-stop-watchdog, design msg-10652).
#
# What this file pins:
#   * Test-WipGcDue: no file / no key / garbage / a future stamp are due; less than 24h is not due;
#     24h or more is due; a [datetime] (what ConvertFrom-Json makes of an ISO string) reads the same
#   * Invoke-WipGcDaily: runs the probe once per day (a second tick the same day spawns nothing);
#     stamps last_run_at BEFORE the run, so a failed or timed-out run still counts; a failure is one
#     log line, never a throw; the summary's notice is sent once, and no notice means no send
#   * wiring: the wrapper dot-sources the lib, calls it once, after the candidate loop, with the
#     bounded probe on scripts/wip_gc.py
#
# Repo convention: plain pwsh with a Check helper, not Pester.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/WipGc.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

# Stand-ins for the wrapper's helpers the lib calls at call time.
$script:logs = @()
function Write-Log { param([string]$Message) $script:logs += $Message }
function Get-ProbeJsonLine { param($Result) return $Result.stdout }
function Get-JsonState {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return @{} }
    try { return (Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable) } catch { return @{} }
}
function Save-JsonState {
    param([string]$Path, [hashtable]$State)
    Set-Content -LiteralPath $Path -Value ($State | ConvertTo-Json -Depth 5) -Encoding utf8
}

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("wip-gc-test-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $now = [datetime]::new(2026, 12, 4, 12, 0, 0, [System.DateTimeKind]::Utc)

    # --- Test-WipGcDue ---------------------------------------------------------------------------
    Check 'no state is due' (Test-WipGcDue -State @{} -NowUtc $now)
    Check 'null state is due' (Test-WipGcDue -State $null -NowUtc $now)
    Check 'empty stamp is due' (Test-WipGcDue -State @{ last_run_at = '' } -NowUtc $now)
    Check 'garbage stamp is due' (Test-WipGcDue -State @{ last_run_at = 'not a time' } -NowUtc $now)
    Check 'future stamp is due' (Test-WipGcDue -State @{ last_run_at = $now.AddHours(3).ToString('o') } -NowUtc $now)
    Check '23h ago is not due' (-not (Test-WipGcDue -State @{ last_run_at = $now.AddHours(-23).ToString('o') } -NowUtc $now))
    Check '24h ago is due' (Test-WipGcDue -State @{ last_run_at = $now.AddHours(-24).ToString('o') } -NowUtc $now)
    Check '[datetime] stamp reads the same' (-not (Test-WipGcDue -State @{ last_run_at = $now.AddHours(-1) } -NowUtc $now))

    # --- Invoke-WipGcDaily -----------------------------------------------------------------------
    $statePath = Join-Path $tmp 'wip-gc.json'
    $script:invoked = 0
    $script:sent = @()
    $script:stampSeenByProbe = $null
    $quiet = '{"kind":"wip_gc","mode":"shadow","items":3,"deleted":0,"would_delete":1,"remote_candidates":0,"kept":2,"errors":0,"notice":null}'
    $loud = '{"kind":"wip_gc","mode":"on","items":3,"deleted":2,"would_delete":0,"remote_candidates":1,"kept":0,"errors":0,"notice":"wip-gc (on): 削除 2 件"}'
    $script:stdout = $quiet
    $probe = {
        param($t)
        $script:invoked++
        $script:stampSeenByProbe = (Get-JsonState -Path $statePath)['last_run_at']
        $script:timeoutSeen = $t
        return @{ ok = $true; code = 0; stdout = $script:stdout }
    }
    $send = { param($m) $script:sent += $m }

    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now -Invoke $probe -Send $send -TimeoutSeconds 60
    Check 'first tick runs the probe once' ($script:invoked -eq 1)
    Check 'the timeout is passed through' ($script:timeoutSeen -eq 60)
    Check 'last_run_at is written before the run' ($null -ne $script:stampSeenByProbe)
    Check 'the summary comes back' ($null -ne $r -and $r.would_delete -eq 1)
    Check 'shadow without a notice sends nothing' ($script:sent.Count -eq 0)
    Check 'a log line carries the counts' (($script:logs -join "`n") -like '*wip-gc: mode=shadow items=3 deleted=0 would_delete=1*')

    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now.AddHours(1) -Invoke $probe -Send $send
    Check 'a second tick the same day spawns nothing' ($script:invoked -eq 1 -and $null -eq $r)
    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now.AddHours(23.9) -Invoke $probe -Send $send
    Check '23.9h later still nothing' ($script:invoked -eq 1)

    $script:stdout = $loud
    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now.AddHours(24) -Invoke $probe -Send $send
    Check '24h later it runs again' ($script:invoked -eq 2)
    Check 'the notice is sent once' ($script:sent.Count -eq 1 -and $script:sent[0] -eq 'wip-gc (on): 削除 2 件')
    $null = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now.AddHours(25) -Invoke $probe -Send $send
    Check 'and not again on the next tick' ($script:sent.Count -eq 1 -and $script:invoked -eq 2)

    # A failed run still counts for the day, and fails open.
    Remove-Item -LiteralPath $statePath
    $script:logs = @()
    $bad = { param($t) $script:invoked++; return @{ ok = $false; error = 'timed out after 60s (process tree killed)' } }
    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now -Invoke $bad -Send $send
    Check 'probe failure returns null' ($null -eq $r)
    Check 'probe failure is logged' (($script:logs -join "`n") -like '*WARN wip-gc: did not run (timed out*')
    $before = $script:invoked
    $null = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now.AddHours(2) -Invoke $bad -Send $send
    Check 'a failed run is not retried the same day' ($script:invoked -eq $before)

    # A throw anywhere is one log line.
    Remove-Item -LiteralPath $statePath
    $script:logs = @()
    $throws = { param($t) throw 'boom' }
    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now -Invoke $throws -Send $send
    Check 'a throw fails open' ($null -eq $r -and ($script:logs -join "`n") -like '*WARN wip-gc: boom*')

    # No JSON on stdout.
    Remove-Item -LiteralPath $statePath
    $script:logs = @()
    $empty = { param($t) return @{ ok = $true; code = 2; stdout = '' } }
    $r = Invoke-WipGcDaily -StatePath $statePath -NowUtc $now -Invoke $empty -Send $send
    Check 'no JSON fails open' ($null -eq $r -and ($script:logs -join "`n") -like '*no JSON*')

    # --- wiring in the wrapper -------------------------------------------------------------------
    $wrapper = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1') -Raw
    Check 'wrapper dot-sources the lib' ($wrapper -match "\. \(Join-Path \`$PSScriptRoot 'lib/WipGc\.ps1'\)")
    Check 'wrapper calls it exactly once' (([regex]::Matches($wrapper, 'Invoke-WipGcDaily -StatePath')).Count -eq 1)
    Check 'the probe runs scripts/wip_gc.py' ($wrapper -match '\$wipGcScript = Join-Path \$repoRoot "scripts\\wip_gc\.py"')
    Check 'the bounded probe is labelled wip-gc' ($wrapper -match "Invoke-BoundedUvProbe -Label 'wip-gc' -TimeoutSeconds \`$t")
    Check 'the timeout is the 60 s constant' ($wrapper -match '\$WipGcTimeoutSeconds = 60')
    $call = $wrapper.IndexOf('Invoke-WipGcDaily -StatePath')
    $loop = $wrapper.IndexOf('foreach ($cand in $candidates)')
    $preLoopEnd = $wrapper.IndexOf('$preLoopSeconds = Get-SweepElapsedSeconds')
    Check 'it runs after the candidate loop (outside the pre-loop budget)' ($loop -gt 0 -and $preLoopEnd -gt 0 -and $call -gt $loop -and $call -gt $preLoopEnd)
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

if ($script:failures -gt 0) { Write-Host "$script:failures failure(s)"; exit 1 }
Write-Host "all passed"
