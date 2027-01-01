# ownership-push wiring (T-conductor-pushes-ownership-evidence B4).
#
# What this file pins:
#   * Test-OwnershipPushDue: no state / no key / garbage / a future stamp are due; inside the
#     interval is not due; at or after the interval is due
#   * Invoke-OwnershipPushTick: an attempt inside the interval is skipped; an attempt after the
#     interval runs; the stamp is the attempt's START, written before the run, so after a failed
#     attempt the next one is still timed from the failed attempt's start; a blank dashboard URL
#     runs nothing and stamps nothing; a throwing probe never throws out of the step
#   * wiring: the wrapper dot-sources the lib and calls it once, after the candidate loop, with the
#     bounded probe on `spirrow_mindwire.cli ownership-push`
#
# Repo convention: plain pwsh with a Check helper, not Pester.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/OwnershipPush.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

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
function Read-Stamp {
    param([string]$Path)
    $raw = (Get-JsonState -Path $Path)['last_attempt_started_at']
    if ($null -eq $raw) { return $null }
    return (ConvertTo-OwnershipPushUtc $raw)
}

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("ownership-push-test-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $t0 = [datetime]::new(2026, 12, 26, 6, 0, 0, [System.DateTimeKind]::Utc)
    $url = 'http://dashboard.invalid'
    $iv = [TimeSpan]::FromMinutes(15)
    $ok = '{"complete":true,"records":3,"send":{"mode":"snapshot","snapshot_status":200,"sent":3,"stopped_after_failure":false}}'

    # --- Test-OwnershipPushDue -------------------------------------------------------------------
    Check 'no state is due' (Test-OwnershipPushDue -State @{} -Interval $iv -NowUtc $t0)
    Check 'null state is due' (Test-OwnershipPushDue -State $null -Interval $iv -NowUtc $t0)
    Check 'garbage stamp is due' (Test-OwnershipPushDue -State @{ last_attempt_started_at = 'x' } -Interval $iv -NowUtc $t0)
    Check 'future stamp is due' (Test-OwnershipPushDue -State @{ last_attempt_started_at = $t0.AddMinutes(5).ToString('o') } -Interval $iv -NowUtc $t0)
    Check '14 min ago is not due' (-not (Test-OwnershipPushDue -State @{ last_attempt_started_at = $t0.AddMinutes(-14).ToString('o') } -Interval $iv -NowUtc $t0))
    Check '15 min ago is due' (Test-OwnershipPushDue -State @{ last_attempt_started_at = $t0.AddMinutes(-15).ToString('o') } -Interval $iv -NowUtc $t0)

    # --- Invoke-OwnershipPushTick: run, skip inside the interval, run after it -------------------
    $statePath = Join-Path $tmp 'ownership-push.json'
    $script:invoked = 0
    $script:stampSeenByProbe = $null
    $okProbe = { param($t) $script:invoked++; $script:stampSeenByProbe = Read-Stamp $statePath
                 @{ ok = $true; code = 0; stdout = $ok; error = $null } }

    $null = Invoke-OwnershipPushTick -StatePath $statePath -Interval $iv -NowUtc $t0 -DashboardUrl $url -Enabled $true -Invoke $okProbe
    Check 'first attempt runs' ($script:invoked -eq 1)
    Check 'the stamp is written before the run' ($script:stampSeenByProbe -eq $t0)
    Check 'a successful run logs its summary' (($script:logs -join "`n") -match 'ownership-push: complete=True records=3 mode=snapshot')

    $null = Invoke-OwnershipPushTick -StatePath $statePath -Interval $iv -NowUtc $t0.AddMinutes(10) -DashboardUrl $url -Enabled $true -Invoke $okProbe
    Check 'an attempt inside the interval is skipped' ($script:invoked -eq 1)
    Check 'a skipped attempt keeps the old stamp' ((Read-Stamp $statePath) -eq $t0)

    $null = Invoke-OwnershipPushTick -StatePath $statePath -Interval $iv -NowUtc $t0.AddMinutes(16) -DashboardUrl $url -Enabled $true -Invoke $okProbe
    Check 'an attempt after the interval runs' ($script:invoked -eq 2)
    Check 'the new stamp is that attempt''s start' ((Read-Stamp $statePath) -eq $t0.AddMinutes(16))

    # --- a failed attempt: the next is timed from the failed attempt's start ---------------------
    $failPath = Join-Path $tmp 'ownership-push-fail.json'
    $script:failInvoked = 0
    $failProbe = { param($t) $script:failInvoked++; @{ ok = $false; code = $null; stdout = ''; error = 'timed out' } }
    $script:logs = @()
    $null = Invoke-OwnershipPushTick -StatePath $failPath -Interval $iv -NowUtc $t0 -DashboardUrl $url -Enabled $true -Invoke $failProbe
    Check 'the failed attempt ran' ($script:failInvoked -eq 1)
    Check 'a failed attempt still stamps its start' ((Read-Stamp $failPath) -eq $t0)
    Check 'a failure is one WARN line' ((@($script:logs | Where-Object { $_ -match '^WARN ownership-push' })).Count -eq 1)
    Check 'the timeout WARN does not claim the probe never ran' ((($script:logs -join "`n") -match 'WARN ownership-push: probe failed or timed out \(timed out\)') -and -not (($script:logs -join "`n") -match 'did not run'))
    $null = Invoke-OwnershipPushTick -StatePath $failPath -Interval $iv -NowUtc $t0.AddMinutes(14) -DashboardUrl $url -Enabled $true -Invoke $failProbe
    Check 'the next attempt is timed from the failed start (skipped at +14 min)' ($script:failInvoked -eq 1)
    $null = Invoke-OwnershipPushTick -StatePath $failPath -Interval $iv -NowUtc $t0.AddMinutes(15) -DashboardUrl $url -Enabled $true -Invoke $failProbe
    Check 'the next attempt is timed from the failed start (runs at +15 min)' ($script:failInvoked -eq 2)

    # --- a throwing probe -----------------------------------------------------------------------
    $throwPath = Join-Path $tmp 'ownership-push-throw.json'
    $threw = $false
    try { $null = Invoke-OwnershipPushTick -StatePath $throwPath -Interval $iv -NowUtc $t0 -DashboardUrl $url -Enabled $true -Invoke { param($t) throw 'boom' } }
    catch { $threw = $true }
    Check 'a throwing probe does not throw out of the step' (-not $threw)
    Check 'a throwing attempt still stamps its start' ((Read-Stamp $throwPath) -eq $t0)

    # --- no dashboard URL ------------------------------------------------------------------------
    $offPath = Join-Path $tmp 'ownership-push-off.json'
    $script:offInvoked = 0
    $offProbe = { param($t) $script:offInvoked++; @{ ok = $true; code = 0; stdout = $ok; error = $null } }
    $null = Invoke-OwnershipPushTick -StatePath $offPath -Interval $iv -NowUtc $t0 -DashboardUrl '' -Enabled $true -Invoke $offProbe
    $null = Invoke-OwnershipPushTick -StatePath $offPath -Interval $iv -NowUtc $t0 -DashboardUrl '   ' -Enabled $true -Invoke $offProbe
    Check 'no dashboard URL: nothing runs, nothing is stamped' ($script:offInvoked -eq 0 -and -not (Test-Path -LiteralPath $offPath))

    # --- B7 opt-in: Test-OwnershipPushEnabled and -Enabled ----------------------------------------
    function Write-Sweep { param([string]$Name, [string]$Text) $p = Join-Path $tmp $Name; Set-Content -LiteralPath $p -Value $Text -Encoding utf8; return $p }
    $script:logs = @()
    Check 'Test-OwnershipPushEnabled: a missing file is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Join-Path $tmp 'nope.json')))
    Check 'Test-OwnershipPushEnabled: a missing key is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's1.json' '{"projects":["spirrow-mindwire"]}')))
    Check 'Test-OwnershipPushEnabled: a section without enabled is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's2.json' '{"ownership_push":{}}')))
    Check 'Test-OwnershipPushEnabled: an explicit false is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's3.json' '{"ownership_push":{"enabled":false}}')))
    Check 'Test-OwnershipPushEnabled: a string "true" is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's4.json' '{"ownership_push":{"enabled":"true"}}')))
    Check 'Test-OwnershipPushEnabled: enabled true (main) is on' (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's5.json' '{"projects":["spirrow-mindwire"],"ownership_push":{"enabled":true}}'))
    Check 'Test-OwnershipPushEnabled: a file that does not parse is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's6.json' '{not json')))
    Check 'Test-OwnershipPushEnabled: a non-object section is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's7.json' '{"ownership_push":true}')))
    Check 'Test-OwnershipPushEnabled: OWNERSHIP_PUSH/ENABLED capitals are off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's8.json' '{"OWNERSHIP_PUSH":{"ENABLED":true}}')))
    Check 'Test-OwnershipPushEnabled: an Enabled key under ownership_push is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's9.json' '{"ownership_push":{"Enabled":true}}')))
    Check 'Test-OwnershipPushEnabled: an Ownership_Push section is off' (-not (Test-OwnershipPushEnabled -SweepConfigPath (Write-Sweep 's10.json' '{"Ownership_Push":{"enabled":true}}')))
    Check 'Test-OwnershipPushEnabled: unparseable and non-object warn' ((@($script:logs | Where-Object { $_ -match '^WARN ownership-push: sweep.json' })).Count -eq 2)
    $disPath = Join-Path $tmp 'ownership-push-disabled.json'
    $script:disInvoked = 0
    $disProbe = { param($t) $script:disInvoked++; @{ ok = $true; code = 0; stdout = $ok; error = $null } }
    $null = Invoke-OwnershipPushTick -StatePath $disPath -Interval $iv -NowUtc $t0 -DashboardUrl $url -Enabled $false -Invoke $disProbe
    Check 'disabled: nothing runs, nothing is stamped' ($script:disInvoked -eq 0 -and -not (Test-Path -LiteralPath $disPath))

    # --- wiring in the wrapper -------------------------------------------------------------------
    $wrapper = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1') -Raw
    Check 'wrapper dot-sources the lib' ($wrapper -match "\. \(Join-Path \`$PSScriptRoot 'lib/OwnershipPush\.ps1'\)")
    Check 'wrapper calls it exactly once' (([regex]::Matches($wrapper, 'Invoke-OwnershipPushTick -StatePath')).Count -eq 1)
    Check 'the probe runs the ownership-push CLI with no sweep.json project list' ($wrapper -match "@\('-m', 'spirrow_mindwire\.cli', 'ownership-push'\)")
    Check 'the wrapper passes the opt-in flag of its sweep.json' ($wrapper -match '-Enabled \(Test-OwnershipPushEnabled -SweepConfigPath \$sweepConfigPath\)')
    Check 'the bounded probe is labelled ownership-push' ($wrapper -match "Invoke-BoundedUvProbe -Label 'ownership-push' -TimeoutSeconds \`$t")
    Check 'the URL passed is the dashboard env' ($wrapper -match '-DashboardUrl "\$env:MINDWIRE_DECISION_DASHBOARD_URL"')
    Check 'the interval is 15 minutes' ($wrapper -match '\$OwnershipPushInterval = \[TimeSpan\]::FromMinutes\(15\)')
    Check 'the wrapper does not add --dry-run' (-not ($wrapper -match "'ownership-push', '--dry-run'"))
    $call = $wrapper.IndexOf('Invoke-OwnershipPushTick -StatePath')
    $loop = $wrapper.IndexOf('foreach ($cand in $candidates)')
    $preLoopEnd = $wrapper.IndexOf('$preLoopSeconds = Get-SweepElapsedSeconds')
    Check 'it runs after the pre-loop budget is measured' ($preLoopEnd -gt 0 -and $call -gt $preLoopEnd)
    # Placement by AST: the call must start after the candidate foreach ENDS, not merely after it begins.
    $tokens = $null; $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseInput($wrapper, [ref]$tokens, [ref]$parseErrors)
    $candLoops = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $n.Variable.VariablePath.UserPath -eq 'cand' -and $n.Condition.Extent.Text -eq '$candidates' }, $true))
    $tickCalls = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
        $n.GetCommandName() -eq 'Invoke-OwnershipPushTick' }, $true))
    Check 'the wrapper has a candidate foreach and one tick call' ($candLoops.Count -ge 1 -and $tickCalls.Count -eq 1)
    if ($candLoops.Count -ge 1 -and $tickCalls.Count -eq 1) {
        $lastLoopEnd = ($candLoops | ForEach-Object { $_.Extent.EndOffset } | Measure-Object -Maximum).Maximum
        Check 'the tick call starts after every candidate foreach ends' ($tickCalls[0].Extent.StartOffset -gt $lastLoopEnd)
    }

    # --- a non-default interval propagates through the tick ---------------------------------------
    $ivPath = Join-Path $tmp 'ownership-push-iv.json'
    $script:ivInvoked = 0
    $ivProbe = { param($t) $script:ivInvoked++; @{ ok = $true; code = 0; stdout = $ok; error = $null } }
    $iv5 = [TimeSpan]::FromMinutes(5)
    $null = Invoke-OwnershipPushTick -StatePath $ivPath -Interval $iv5 -NowUtc $t0 -DashboardUrl $url -Enabled $true -Invoke $ivProbe
    $null = Invoke-OwnershipPushTick -StatePath $ivPath -Interval $iv5 -NowUtc $t0.AddMinutes(4) -DashboardUrl $url -Enabled $true -Invoke $ivProbe
    Check 'a 5-minute interval skips at +4 min' ($script:ivInvoked -eq 1)
    $null = Invoke-OwnershipPushTick -StatePath $ivPath -Interval $iv5 -NowUtc $t0.AddMinutes(5) -DashboardUrl $url -Enabled $true -Invoke $ivProbe
    Check 'a 5-minute interval runs at +5 min' ($script:ivInvoked -eq 2)
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

if ($script:failures -gt 0) { Write-Host "$script:failures failure(s)"; exit 1 }
Write-Host "all passed"
