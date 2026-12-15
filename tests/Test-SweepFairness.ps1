# Launch fairness for the scheduled sweep (T-sweep-starves-deep-candidates).
#
# Spec: Bohr msg-5592 (consolidated design), amended by msg-5596 (first-gate exception and the
# admission-attempt invariant). What this file pins:
#   * round-robin: with 108 LAUNCH candidates and every launched thread doing work, every one of
#     them is launched within L ticks (the old head-first + break order launched only the head)
#   * the gate lane (token pr-review): launched in the same tick whatever the head did; at most G=3
#     launches; cut by G or by the gate budget, it comes first on the next tick
#   * K-budget stops both lanes and keeps launch_wait_since
#   * launch_wait_since: kept through DEFER / held, cleared by SKIP and by a launch, and not reset by
#     W-2c's last_evaluated_at refresh
#   * the two clocks and the admission rules, the first-gate exception, and the invariant (as a
#     randomised property test)
#   * budget resolution: argument > env > default; Gate >= Launch aborts
#   * launch-wait starvation at 6h, in the log helper and in the digest
#   * wiring: the wrapper's dispatch loop actually calls these functions
#
# The tick simulation (Invoke-SimTick) is a skeleton of the wrapper's dispatch loop that calls the
# SAME functions from deploy/lib/SweepFairness.ps1 the wrapper calls. The decisions (order, lane,
# admission, post-run break, wait bookkeeping) live in the lib, so the simulation exercises the real
# rules. The wiring pins at the end check that the wrapper's loop still calls them.
#
# One path here is modelled but does not exist in the wrapper today: an admitted attempt that does
# NOT launch (`lease-busy`). The wrapper has no lease gate in its candidate loop (deploy/lib/Lease.ps1
# is reader-only there), and commit-launch failure aborts the tick (fail-closed, unchanged). The
# scheduler still has to handle the case, because msg-5594/5596 define G and the exception over it,
# so the simulation injects it through $LeaseOk.
#
# The clock is simulated (seconds as numbers); nothing here sleeps.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/SweepFairness.ps1')
. (Join-Path $repoRoot 'deploy/lib/Summon.ps1')
. (Join-Path $repoRoot 'deploy/lib/StopReason.ps1')

$sweepScript = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw "deploy/run-conductor-scheduled.ps1 does not parse" }
$functions = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in 'Update-EvaluatedTimestamp', 'ConvertTo-UtcInstant', 'Format-DurationDigest', 'Get-ParkedRowTag',
                  'New-DailyDigest', 'Get-StarvedKeys') {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
$script:StarvedThreshold = [TimeSpan]::FromHours(24)

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

function New-Cand { param([string]$Key) [PSCustomObject]@{ key = $Key; project = ($Key -split '/')[0]; thread_id = ($Key -split '/')[1] } }
function New-Verdict {
    param([string]$Decision = 'launch', [string]$Token = 'heisenberg')
    [PSCustomObject]@{ decision = $Decision; token = $Token; reason = 'test' }
}

# One tick of the dispatch loop. Seconds are simulated: $PreLoop is tickElapsed at loop start
# (sync + probes + decide), and each launch advances the clock by & $RunSeconds.
function Invoke-SimTick {
    param(
        [array]$Candidates, [hashtable]$Verdicts, [hashtable]$State, [datetime]$Now,
        [int]$LaunchBudget = 120, [int]$GateBudget = 60, [double]$PreLoop = 10,
        [scriptblock]$RunSeconds = { param($k) 1 },
        [scriptblock]$Rounds = { param($k) 1 },
        [scriptblock]$LeaseOk = { param($k) $true },
        [scriptblock]$LeaseSeconds = { param($k) 0.5 },
        [scriptblock]$ExitCode = { param($k) 0 },
        [int]$K = 2
    )
    Update-LaunchWaitFromVerdicts -EvaluatedState $State -Verdicts $Verdicts -Now $Now
    $ordered = Get-OrderedSweepCandidates -Candidates $Candidates -Verdicts $Verdicts -EvaluatedState $State -Now $Now
    $gateCount = @($ordered | Where-Object { $Verdicts.ContainsKey($_.key) -and (Get-SweepLane -Verdict $Verdicts[$_.key]) -eq 'gate' }).Count
    $sched = New-LaunchScheduler -LaunchBudgetSeconds $LaunchBudget -GateBudgetSeconds $GateBudget
    $t = $PreLoop
    $launched = @()
    $breakReason = $null
    $failures = 0
    foreach ($c in $ordered) {
        $v = if ($Verdicts.ContainsKey($c.key)) { $Verdicts[$c.key] } else { $null }
        $lane = Get-SweepLane -Verdict $v
        if ($lane -eq 'none') { continue }
        $adm = Request-LaunchAdmission -Scheduler $sched -Lane $lane -Key $c.key -TickElapsed $t -LoopElapsed ($t - $PreLoop)
        if (-not $adm.admit) {
            if ($adm.scope -eq 'break') { $breakReason = 'time-budget'; break }
            continue
        }
        if (-not (& $LeaseOk $c.key)) {
            Complete-LaunchAttempt -Scheduler $sched -Lane $lane -Outcome 'lease-busy'
            $t += (& $LeaseSeconds $c.key)
            continue
        }
        Complete-LaunchAttempt -Scheduler $sched -Lane $lane -Outcome 'launched'
        Clear-LaunchWait -EvaluatedState $State -Key $c.key
        $launched += $c.key
        $t += (& $RunSeconds $c.key)
        if ((& $ExitCode $c.key) -ne 0) {
            $failures++
            if ($failures -ge $K) { $breakReason = 'k-budget-hit'; break }
            continue
        }
        if ((Get-PostRunAction -Lane $lane -Rounds (& $Rounds $c.key)) -eq 'break') { break }
    }
    return @{ launched = $launched; breakReason = $breakReason; sched = $sched; gateCount = $gateCount; ordered = $ordered }
}

$t0 = [datetime]::Parse('2026-10-02T00:00:00Z').ToUniversalTime()

# =============================================================================================
Write-Host "round-robin — 108 LAUNCH candidates, every launch does work, all launched within L ticks"
$cands108 = @(0..107 | ForEach-Object { New-Cand ("p/T-{0:D3}" -f $_) })
$v108 = @{}; foreach ($c in $cands108) { $v108[$c.key] = New-Verdict }
$st = @{}
$firstLaunchTick = @{}
$headLaunches = 0
for ($tick = 0; $tick -lt 108; $tick++) {
    $r = Invoke-SimTick -Candidates $cands108 -Verdicts $v108 -State $st -Now $t0.AddMinutes($tick)
    foreach ($k in $r.launched) { if (-not $firstLaunchTick.ContainsKey($k)) { $firstLaunchTick[$k] = $tick } }
    if ($r.launched -contains 'p/T-000') { $headLaunches++ }
}
Check "every one of the 108 candidates launched within 108 ticks" ($firstLaunchTick.Count -eq 108) "launched=$($firstLaunchTick.Count)"
Check "the head was launched once in those 108 ticks, not every tick" ($headLaunches -eq 1) "headLaunches=$headLaunches"
Check "the deepest candidate (sweep position 108) got its turn" ($firstLaunchTick.ContainsKey('p/T-107'))
$maxWait = ($firstLaunchTick.Values | Measure-Object -Maximum).Maximum
Check "worst-case first launch is tick L-1 = 107" ($maxWait -eq 107) "max=$maxWait"
# Second lap: the head waits behind everyone it already passed.
$r = Invoke-SimTick -Candidates $cands108 -Verdicts $v108 -State $st -Now $t0.AddMinutes(108)
Check "lap 2 starts again with the candidate that has waited longest (the head, launched first in lap 1)" ($r.launched[0] -eq 'p/T-000') "got=$($r.launched -join ',')"

# =============================================================================================
# T-head-skip-progress-path-launch-rate-premise (Bohr msg-6040 D2). head_skip.py gives the progress
# path no rate cap on purpose; what keeps a thread that LAUNCHes on every tick from starving the
# others is this ordering, so it is pinned here: a candidate launched on consecutive ticks while it
# was the only LAUNCH candidate does not keep the front once another LAUNCH candidate is waiting.
Write-Host "progress path — a candidate launched on consecutive ticks yields to a waiting LAUNCH candidate"
$cP = @((New-Cand 'p/T-progress'), (New-Cand 'p/T-other'))
$stP = @{}
$vAlone = @{ 'p/T-progress' = (New-Verdict); 'p/T-other' = (New-Verdict -Decision 'skip') }
$aloneLaunches = 0
for ($tick = 0; $tick -lt 3; $tick++) {
    $r = Invoke-SimTick -Candidates $cP -Verdicts $vAlone -State $stP -Now $t0.AddMinutes($tick)
    if (@($r.launched) -contains 'p/T-progress') { $aloneLaunches++ }
}
Check "while it is the only LAUNCH candidate, the progress-path thread launches on every tick (no cap)" ($aloneLaunches -eq 3) "launches=$aloneLaunches"
$vBoth = @{ 'p/T-progress' = (New-Verdict); 'p/T-other' = (New-Verdict) }
# Tick 3: both wait from this tick, so the tie falls to sweep.json order and p/T-progress goes again;
# the role lane breaks on its worked run, so p/T-other waits.
$r3 = Invoke-SimTick -Candidates $cP -Verdicts $vBoth -State $stP -Now $t0.AddMinutes(3)
Check "tick 3: the tie falls to sweep.json order and the role lane breaks after one worked run" ((@($r3.launched) -join ',') -eq 'p/T-progress') "got=$($r3.launched -join ',')"
# Tick 4: p/T-progress's wait was cleared by its launch, p/T-other has waited since tick 3.
$r4 = Invoke-SimTick -Candidates $cP -Verdicts $vBoth -State $stP -Now $t0.AddMinutes(4)
Check "tick 4: the waiting candidate is launched ahead of the one launched on consecutive ticks" ((@($r4.launched) -join ',') -eq 'p/T-other') "got=$($r4.launched -join ',')"
$r5 = Invoke-SimTick -Candidates $cP -Verdicts $vBoth -State $stP -Now $t0.AddMinutes(5)
Check "tick 5: the two alternate, so neither holds the front" ((@($r5.launched) -join ',') -eq 'p/T-progress') "got=$($r5.launched -join ',')"

# =============================================================================================
Write-Host "gate lane — launched in the same tick whatever the head did"
$cG = @((New-Cand 'p/T-head'), (New-Cand 'p/T-mid'), (New-Cand 'p/T-gate-deep'))
$vG = @{ 'p/T-head' = (New-Verdict); 'p/T-mid' = (New-Verdict); 'p/T-gate-deep' = (New-Verdict -Token 'pr-review') }
$r = Invoke-SimTick -Candidates $cG -Verdicts $vG -State @{} -Now $t0
Check "gate at the bottom of sweep.json launched" ($r.launched -contains 'p/T-gate-deep')
Check "gate launched before the role turn" ($r.launched[0] -eq 'p/T-gate-deep') "order=$($r.launched -join ',')"
Check "one role turn after it (head did work and broke the role lane)" (($r.launched -join ',') -eq 'p/T-gate-deep,p/T-head') "order=$($r.launched -join ',')"

Write-Host "gate lane — gates that do work do not break the sweep"
$cG2 = @(1..3 | ForEach-Object { New-Cand "p/T-g$_" }) + @(New-Cand 'p/T-role')
$vG2 = @{}; foreach ($c in $cG2) { $vG2[$c.key] = if ($c.key -like '*-g*') { New-Verdict -Token 'pr-review' } else { New-Verdict } }
$r = Invoke-SimTick -Candidates $cG2 -Verdicts $vG2 -State @{} -Now $t0 -Rounds { param($k) 3 }
Check "3 working gates and then the role turn all ran" ($r.launched.Count -eq 4) "order=$($r.launched -join ',')"

Write-Host "gate lane — capped at G=3 launches; the cut gates lead the next tick"
$cG5 = @(1..5 | ForEach-Object { New-Cand "p/T-g$_" })
$vG5 = @{}; foreach ($c in $cG5) { $vG5[$c.key] = New-Verdict -Token 'pr-review' }
$stG5 = @{}
$r = Invoke-SimTick -Candidates $cG5 -Verdicts $vG5 -State $stG5 -Now $t0
Check "tick 1 launches exactly 3 gates" ($r.launched.Count -eq 3) "launched=$($r.launched -join ',')"
Check "the cap is recorded as gate-cap" ($r.sched.gate_closed_reason -eq 'gate-cap')
Check "g4/g5 keep launch_wait_since" (($null -ne (Get-LaunchWaitSince $stG5 'p/T-g4')) -and ($null -ne (Get-LaunchWaitSince $stG5 'p/T-g5')))
$r = Invoke-SimTick -Candidates $cG5 -Verdicts $vG5 -State $stG5 -Now $t0.AddMinutes(1)
Check "tick 2 launches g4 and g5 first" ((($r.launched | Select-Object -First 2) -join ',') -eq 'p/T-g4,p/T-g5') "launched=$($r.launched -join ',')"

Write-Host "gate lane — cut by the gate budget; the cut gate leads the next tick; the role turn still runs"
$cGB = @((New-Cand 'p/T-role'), (New-Cand 'p/T-g1'), (New-Cand 'p/T-g2'), (New-Cand 'p/T-g3'))
$vGB = @{ 'p/T-role' = (New-Verdict) }; foreach ($g in 'p/T-g1', 'p/T-g2', 'p/T-g3') { $vGB[$g] = New-Verdict -Token 'pr-review' }
$stGB = @{}
$r = Invoke-SimTick -Candidates $cGB -Verdicts $vGB -State $stGB -Now $t0 -PreLoop 10 -RunSeconds { param($k) if ($k -like '*-g*') { 40 } else { 1 } }
# g1 at loop 0 (exception), g2 at loop 40 (< 60), g3 at loop 80 (refused), role at tick 90 (< 120)
Check "g1 and g2 launched, g3 cut by gate-budget" ((($r.launched | Where-Object { $_ -like '*-g*' }) -join ',') -eq 'p/T-g1,p/T-g2') "launched=$($r.launched -join ',')"
Check "gate-budget recorded" ($r.sched.gate_closed_reason -eq 'gate-budget')
Check "role turn admitted after the gate lane closed" ($r.launched -contains 'p/T-role')
$r = Invoke-SimTick -Candidates $cGB -Verdicts $vGB -State $stGB -Now $t0.AddMinutes(1)
Check "next tick: g3 is the first launch" ($r.launched[0] -eq 'p/T-g3') "launched=$($r.launched -join ',')"

# =============================================================================================
Write-Host "K-budget — failures in either lane count to the same K, both lanes stop, waits kept"
$cK = @((New-Cand 'p/T-g1'), (New-Cand 'p/T-g2'), (New-Cand 'p/T-g3'), (New-Cand 'p/T-role'))
$vK = @{ 'p/T-role' = (New-Verdict) }; foreach ($g in 'p/T-g1', 'p/T-g2', 'p/T-g3') { $vK[$g] = New-Verdict -Token 'pr-review' }
$stK = @{}
$r = Invoke-SimTick -Candidates $cK -Verdicts $vK -State $stK -Now $t0 -ExitCode { param($k) 1 }
Check "breaks with k-budget-hit after 2 gate failures" (($r.breakReason -eq 'k-budget-hit') -and $r.launched.Count -eq 2) "reason=$($r.breakReason) launched=$($r.launched -join ',')"
Check "the role lane did not run" (-not ($r.launched -contains 'p/T-role'))
Check "g3 and the role turn keep launch_wait_since" (($null -ne (Get-LaunchWaitSince $stK 'p/T-g3')) -and ($null -ne (Get-LaunchWaitSince $stK 'p/T-role')))
Check "the launched (failed) gates had it cleared" ($null -eq (Get-LaunchWaitSince $stK 'p/T-g1'))

# =============================================================================================
Write-Host "launch_wait_since lifecycle — DEFER / held keep it, SKIP clears it, LAUNCH sets it once"
$old = $t0.AddHours(-3).ToString('o')
$stL = @{
    'p/T-defer' = @{ launch_wait_since = $old }
    'p/T-held'  = @{ launch_wait_since = $old }
    'p/T-skip'  = @{ launch_wait_since = $old }
    'p/T-again' = @{ launch_wait_since = $old }
}
$vL = @{ 'p/T-defer' = (New-Verdict -Decision 'defer'); 'p/T-skip' = (New-Verdict -Decision 'skip'); 'p/T-again' = (New-Verdict); 'p/T-new' = (New-Verdict) }
Update-LaunchWaitFromVerdicts -EvaluatedState $stL -Verdicts $vL -Now $t0
Check "DEFER keeps it" ((Get-LaunchWaitSince $stL 'p/T-defer') -eq [datetime]::Parse($old).ToUniversalTime())
Check "held (no verdict) keeps it" ((Get-LaunchWaitSince $stL 'p/T-held') -eq [datetime]::Parse($old).ToUniversalTime())
Check "SKIP clears it" ($null -eq (Get-LaunchWaitSince $stL 'p/T-skip'))
Check "LAUNCH does not move an existing value forward" ((Get-LaunchWaitSince $stL 'p/T-again') -eq [datetime]::Parse($old).ToUniversalTime())
Check "LAUNCH sets a missing value to now" ((Get-LaunchWaitSince $stL 'p/T-new') -eq $t0)

Write-Host "launch_wait_since survives the W-2c refresh (Update-EvaluatedTimestamp)"
$stW = @{ 'p/T-x' = @{ first_seen_at = $t0.AddDays(-2).ToString('o'); launch_wait_since = $t0.AddHours(-7).ToString('o') } }
Update-EvaluatedTimestamp -State $stW -Key 'p/T-x' -Now $t0
Check "last_evaluated_at refreshed" ((ConvertTo-UtcInstant $stW['p/T-x'].last_evaluated_at) -eq $t0)
Check "launch_wait_since unchanged" ((Get-LaunchWaitSince $stW 'p/T-x') -eq $t0.AddHours(-7))
Check "first_seen_at unchanged" ((ConvertTo-UtcInstant $stW['p/T-x'].first_seen_at) -eq $t0.AddDays(-2))
# JSON round trip: ConvertFrom-Json turns the ISO string into [DateTime] / PSCustomObject rows.
$rt = @{}; foreach ($p in (($stW | ConvertTo-Json -Depth 5 | ConvertFrom-Json).PSObject.Properties)) { $rt[$p.Name] = $p.Value }
Check "launch_wait_since reads back after a JSON round trip" ((Get-LaunchWaitSince $rt 'p/T-x') -eq $t0.AddHours(-7))
Update-EvaluatedTimestamp -State $rt -Key 'p/T-x' -Now $t0.AddMinutes(1)
Check "and survives a refresh of the round-tripped row" ((Get-LaunchWaitSince $rt 'p/T-x') -eq $t0.AddHours(-7))

Write-Host "ordering — LAUNCH candidates oldest wait first, ties in sweep.json order, non-launch first"
$cO = @('p/T-a', 'p/T-b', 'p/T-c', 'p/T-skip', 'p/T-d') | ForEach-Object { New-Cand $_ }
$vO = @{ 'p/T-a' = (New-Verdict); 'p/T-b' = (New-Verdict); 'p/T-c' = (New-Verdict); 'p/T-skip' = (New-Verdict -Decision 'skip'); 'p/T-d' = (New-Verdict -Token 'pr-review') }
$stO = @{ 'p/T-c' = @{ launch_wait_since = $t0.AddHours(-1).ToString('o') }; 'p/T-a' = @{ launch_wait_since = $t0.ToString('o') }; 'p/T-b' = @{ launch_wait_since = $t0.ToString('o') } }
$ord = (Get-OrderedSweepCandidates -Candidates $cO -Verdicts $vO -EvaluatedState $stO -Now $t0 | ForEach-Object { $_.key }) -join ','
Check "order = skip, gate, then c (older), a, b (tie by sweep order)" ($ord -eq 'p/T-skip,p/T-d,p/T-c,p/T-a,p/T-b') "got=$ord"

# PR #406 gate advisory: a value stored this tick (written as 'o', parsed back) and the $Now
# fallback for a missing value must compare EQUAL, so the tie falls to sweep.json order. A $Now
# with sub-tick-irrelevant but non-zero fractional ticks is used on purpose.
$nowFrac = $t0.AddTicks(1234567)
$cT = @('p/T-fallback', 'p/T-stored') | ForEach-Object { New-Cand $_ }
$vT = @{ 'p/T-fallback' = (New-Verdict); 'p/T-stored' = (New-Verdict) }
$stT2 = @{}
Set-LaunchWaitPending -EvaluatedState $stT2 -Key 'p/T-stored' -Now $nowFrac
$ordT = (Get-OrderedSweepCandidates -Candidates $cT -Verdicts $vT -EvaluatedState $stT2 -Now $nowFrac | ForEach-Object { $_.key }) -join ','
Check "stored-this-tick and fallback keys tie, so sweep.json order decides" ($ordT -eq 'p/T-fallback,p/T-stored') "got=$ordT"
Check "the stored value round-trips to the exact tick" ((Get-LaunchWaitSince $stT2 'p/T-stored').Ticks -eq $nowFrac.Ticks)

# =============================================================================================
Write-Host "budgets — slow decide (Gate < pre-loop < Launch) with one gate: gate exactly 1, then role 1"
$cS = @((New-Cand 'p/T-role'), (New-Cand 'p/T-gate'))
$vS = @{ 'p/T-role' = (New-Verdict); 'p/T-gate' = (New-Verdict -Token 'pr-review') }
$r = Invoke-SimTick -Candidates $cS -Verdicts $vS -State @{} -Now $t0 -PreLoop 65
Check "gate launched (not starved by the slow decide)" (($r.launched -join ',') -eq 'p/T-gate,p/T-role') "launched=$($r.launched -join ',')"

Write-Host "budgets — slow decide does not shrink the gate lane (loopElapsed excludes decide)"
$cS3 = @(1..3 | ForEach-Object { New-Cand "p/T-g$_" }) + @(New-Cand 'p/T-role')
$vS3 = @{}; foreach ($c in $cS3) { $vS3[$c.key] = if ($c.key -like '*-g*') { New-Verdict -Token 'pr-review' } else { New-Verdict } }
$r = Invoke-SimTick -Candidates $cS3 -Verdicts $vS3 -State @{} -Now $t0 -PreLoop 65
Check "3 gates and the role turn launched" ($r.launched.Count -eq 4) "launched=$($r.launched -join ',')"

Write-Host "budgets — loopElapsed past the gate budget stops later gates; the role turn is still admitted"
$r = Invoke-SimTick -Candidates $cS3 -Verdicts $vS3 -State @{} -Now $t0 -PreLoop 5 -RunSeconds { param($k) if ($k -like '*-g*') { 61 } else { 1 } }
Check "only the first gate launched" ((($r.launched | Where-Object { $_ -like '*-g*' }).Count) -eq 1) "launched=$($r.launched -join ',')"
Check "role turn launched (tick 66 < 120)" ($r.launched -contains 'p/T-role')

Write-Host "budgets — pre-loop >= Launch: nothing launches, time-budget, waits kept"
$stT = @{}
$r = Invoke-SimTick -Candidates $cS3 -Verdicts $vS3 -State $stT -Now $t0 -PreLoop 125
Check "zero launches" ($r.launched.Count -eq 0)
Check "breakReason=time-budget" ($r.breakReason -eq 'time-budget')
Check "every LAUNCH candidate keeps launch_wait_since" (@($cS3 | Where-Object { $null -eq (Get-LaunchWaitSince $stT $_.key) }).Count -eq 0)
$wrapperText = Get-Content -LiteralPath $sweepScript -Raw
Check "wrapper carries the WARN 'decide overhead exceeds launch budget'" ($wrapperText.Contains('decide overhead exceeds launch budget'))

Write-Host "budgets — role turn refused once the tick budget is spent"
$cR = @((New-Cand 'p/T-r1'), (New-Cand 'p/T-r2'))
$vR = @{ 'p/T-r1' = (New-Verdict); 'p/T-r2' = (New-Verdict) }
$r = Invoke-SimTick -Candidates $cR -Verdicts $vR -State @{} -Now $t0 -PreLoop 10 -Rounds { param($k) 0 } -RunSeconds { param($k) 115 }
Check "no-work role turn advances, but the next is refused at tick 125" ((($r.launched -join ',') -eq 'p/T-r1') -and $r.breakReason -eq 'time-budget') "launched=$($r.launched -join ',') reason=$($r.breakReason)"

Write-Host "budget resolution — argument > env > default; Gate >= Launch aborts"
$b = Resolve-SweepBudgets -LaunchArgument 0 -GateArgument 0 -LaunchEnv '' -GateEnv ''
Check "defaults 120 / 60" (($b.launch -eq 120) -and ($b.gate -eq 60) -and $b.launch_source -eq 'default')
$b = Resolve-SweepBudgets -LaunchArgument 0 -GateArgument 0 -LaunchEnv '200' -GateEnv '90'
Check "env over default" (($b.launch -eq 200) -and ($b.gate -eq 90) -and $b.gate_source -eq 'env')
$b = Resolve-SweepBudgets -LaunchArgument 300 -GateArgument 100 -LaunchEnv '200' -GateEnv '90'
Check "argument over env" (($b.launch -eq 300) -and ($b.gate -eq 100) -and $b.launch_source -eq 'argument')
$b = Resolve-SweepBudgets -LaunchArgument 300 -GateArgument 0 -LaunchEnv '' -GateEnv '90'
Check "each budget resolves independently" (($b.launch -eq 300) -and ($b.gate -eq 90))
foreach ($bad in @(@(60, 60), @(60, 61))) {
    $threw = $false
    try { [void](Resolve-SweepBudgets -LaunchArgument $bad[0] -GateArgument $bad[1] -LaunchEnv '' -GateEnv '') } catch { $threw = $_.Exception.Message -match 'must be less than' }
    Check "Gate=$($bad[1]) >= Launch=$($bad[0]) throws (tick aborts)" $threw
}
$threw = $false
try { [void](Resolve-SweepBudgets -LaunchArgument 0 -GateArgument 0 -LaunchEnv 'abc' -GateEnv '') } catch { $threw = $_.Exception.Message -match 'not a positive integer' }
Check "a non-integer env value throws rather than falling back" $threw
$launchParam = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'LaunchBudgetSeconds' }
$gateParam = $ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'GateBudgetSeconds' }
Check "wrapper declares -LaunchBudgetSeconds and -GateBudgetSeconds" (($null -ne $launchParam) -and ($null -ne $gateParam))

# =============================================================================================
Write-Host "lease-busy (modelled non-launch) — exception, G, and the gate budget"
$cL = @(1..5 | ForEach-Object { New-Cand "p/T-g$_" }) + @(New-Cand 'p/T-role')
$vL5 = @{}; foreach ($c in $cL) { $vL5[$c.key] = if ($c.key -like '*-g*') { New-Verdict -Token 'pr-review' } else { New-Verdict } }

$r = Invoke-SimTick -Candidates $cL -Verdicts $vL5 -State @{} -Now $t0 -PreLoop 65 -LeaseOk { param($k) $k -ne 'p/T-g1' }
Check "first gate lease-busy, second launches under the normal rule even with decide > Gate" ($r.launched[0] -eq 'p/T-g2') "launched=$($r.launched -join ',')"
$exc = @($r.sched.attempts | Where-Object { $_.exception })
Check "only the first gate candidate used the exception" (($exc.Count -eq 1) -and $exc[0].key -eq 'p/T-g1')

$stLB = @{}
$r = Invoke-SimTick -Candidates $cL -Verdicts $vL5 -State $stLB -Now $t0 -LeaseOk { param($k) $k -notlike '*-g*' }
Check "all gates lease-busy: role turn still launched" (($r.launched -join ',') -eq 'p/T-role') "launched=$($r.launched -join ',')"
Check "all gates keep launch_wait_since" (@(1..5 | Where-Object { $null -eq (Get-LaunchWaitSince $stLB "p/T-g$_") }).Count -eq 0)

$r = Invoke-SimTick -Candidates $cL -Verdicts $vL5 -State @{} -Now $t0 -LeaseOk { param($k) $k -notin @('p/T-g1', 'p/T-g2') }
Check "non-launch attempts do not count toward G (2 busy, then 3 launched)" ((@($r.launched | Where-Object { $_ -like '*-g*' }) -join ',') -eq 'p/T-g3,p/T-g4,p/T-g5') "launched=$($r.launched -join ',')"

$r = Invoke-SimTick -Candidates $cL -Verdicts $vL5 -State @{} -Now $t0 -PreLoop 5 -LeaseOk { param($k) $k -notlike '*-g*' } -LeaseSeconds { param($k) 25 }
# busy attempts at loop 0 (exception), 25, 50; at 75 the gate budget closes the lane; role at tick 80
Check "failing gate attempts stop at the gate budget (3 attempts, not 5)" (@($r.sched.attempts | Where-Object { $_.lane -eq 'gate' -and $_.admitted }).Count -eq 3)
Check "and the role turn is admitted in what is left of the launch budget" ($r.launched -contains 'p/T-role')

Write-Host "admission — the first-gate exception, unit level"
# In the dispatch order gates come right after the non-launch candidates, so loopElapsed is ~0 at
# the first gate and the exception rarely decides anything in a tick. Pin it directly, so removing
# it fails here and not only in the bookkeeping check above.
$sx = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
$a1 = Request-LaunchAdmission -Scheduler $sx -Lane 'gate' -Key 'g1' -TickElapsed 90 -LoopElapsed 70
$a2 = Request-LaunchAdmission -Scheduler $sx -Lane 'gate' -Key 'g2' -TickElapsed 90 -LoopElapsed 70
$a3 = Request-LaunchAdmission -Scheduler $sx -Lane 'role' -Key 'r1' -TickElapsed 90 -LoopElapsed 70
Check "first gate admitted on the tick budget alone (loopElapsed 70 >= gate 60)" ($a1.admit -and $a1.exception)
Check "second gate refused by the gate budget (scope skip-lane)" ((-not $a2.admit) -and $a2.reason -eq 'gate-budget' -and $a2.scope -eq 'skip-lane')
Check "role turn admitted (tick 90 < 120)" ($a3.admit)
$sy = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
$b1 = Request-LaunchAdmission -Scheduler $sy -Lane 'gate' -Key 'g1' -TickElapsed 120 -LoopElapsed 0
Check "first gate refused once tickElapsed >= Launch (scope break), and the exception is spent" ((-not $b1.admit) -and $b1.scope -eq 'break' -and $sy.first_gate_evaluated)
$sz = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
$c1 = Request-LaunchAdmission -Scheduler $sz -Lane 'role' -Key 'r1' -TickElapsed 119.9 -LoopElapsed 0
$c2 = Request-LaunchAdmission -Scheduler $sz -Lane 'role' -Key 'r2' -TickElapsed 120 -LoopElapsed 0
Check "role: 119.9 admitted, 120 refused (strict <)" ($c1.admit -and (-not $c2.admit) -and $c2.reason -eq 'time-budget')

# =============================================================================================
Write-Host "property — gate candidates present and a role turn admitted => a gate was attempted first"
$rng = [System.Random]::new(20261002)
$violations = 0; $exceptionMisuse = 0; $rolesAdmittedWithGates = 0
for ($i = 0; $i -lt 400; $i++) {
    $n = $rng.Next(1, 12)
    $cP = @(0..($n - 1) | ForEach-Object { New-Cand "p/T-$_" })
    $vP = @{}
    foreach ($c in $cP) {
        $roll = $rng.Next(0, 10)
        $vP[$c.key] = if ($roll -lt 4) { New-Verdict -Token 'pr-review' } elseif ($roll -lt 8) { New-Verdict } elseif ($roll -lt 9) { New-Verdict -Decision 'defer' } else { New-Verdict -Decision 'skip' }
    }
    $durations = @{}; $busy = @{}; $busySec = @{}; $rounds = @{}
    foreach ($c in $cP) {
        $durations[$c.key] = $rng.Next(0, 90); $busy[$c.key] = ($rng.Next(0, 3) -eq 0)
        $busySec[$c.key] = $rng.Next(0, 30); $rounds[$c.key] = $rng.Next(0, 2)
    }
    $launchB = $rng.Next(30, 200); $gateB = $rng.Next(1, $launchB)
    $r = Invoke-SimTick -Candidates $cP -Verdicts $vP -State @{} -Now $t0 -LaunchBudget $launchB -GateBudget $gateB `
        -PreLoop ($rng.Next(0, 220)) -RunSeconds { param($k) $durations[$k] }.GetNewClosure() `
        -LeaseOk { param($k) -not $busy[$k] }.GetNewClosure() -LeaseSeconds { param($k) $busySec[$k] }.GetNewClosure() `
        -Rounds { param($k) $rounds[$k] }.GetNewClosure()
    if ($null -ne (Test-GateAdmissionInvariant -Scheduler $r.sched -GateCandidateCount $r.gateCount)) { $violations++ }
    $gateAttempts = @($r.sched.attempts | Where-Object { $_.lane -eq 'gate' })
    $exc = @($r.sched.attempts | Where-Object { $_.exception })
    if ($exc.Count -gt 1 -or ($exc.Count -eq 1 -and $exc[0].key -ne $gateAttempts[0].key)) { $exceptionMisuse++ }
    if ($r.gateCount -gt 0 -and @($r.sched.attempts | Where-Object { $_.lane -eq 'role' -and $_.admitted }).Count -gt 0) { $rolesAdmittedWithGates++ }
}
Check "invariant holds in 400 randomised ticks" ($violations -eq 0) "violations=$violations"
Check "exception used only by the first gate candidate" ($exceptionMisuse -eq 0) "misuse=$exceptionMisuse"
Check "the property was exercised (role admitted alongside gate candidates in some ticks)" ($rolesAdmittedWithGates -gt 20) "n=$rolesAdmittedWithGates"

Write-Host "property — the invariant checker itself catches a violation"
$bad = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
[void]$bad.attempts.Add([PSCustomObject]@{ key = 'p/T-r'; lane = 'role'; admitted = $true; reason = 'ok'; exception = $false; outcome = 'launched' })
Check "role admitted with gate candidates and no gate attempt -> reported" ($null -ne (Test-GateAdmissionInvariant -Scheduler $bad -GateCandidateCount 1))

# =============================================================================================
Write-Host "launch-wait starvation — 6h, separate from the evaluation metric"
$six = [TimeSpan]::FromHours(6)
$stS = @{
    'p/T-old'   = @{ last_evaluated_at = $t0.ToString('o'); launch_wait_since = $t0.AddHours(-31).ToString('o') }
    'p/T-edge'  = @{ last_evaluated_at = $t0.ToString('o'); launch_wait_since = $t0.AddHours(-6).ToString('o') }
    'p/T-young' = @{ last_evaluated_at = $t0.ToString('o'); launch_wait_since = $t0.AddHours(-5).ToString('o') }
    'p/T-gone'  = @{ last_evaluated_at = $t0.ToString('o'); launch_wait_since = $t0.AddHours(-40).ToString('o') }
}
$live = @('p/T-old', 'p/T-edge', 'p/T-young')
$lw = Get-LaunchWaitStarved -EvaluatedState $stS -LiveKeys $live -Now $t0 -Threshold $six
Check "31h and exactly 6h are reported, 5h is not, non-live is not" ((($lw | ForEach-Object { $_.key }) -join ',') -eq 'p/T-old,p/T-edge') "got=$(($lw | ForEach-Object { $_.key }) -join ',')"
Check "the evaluation metric does not see them (all evaluated this tick)" ((Get-StarvedKeys -EvaluatedState $stS -Now $t0 -LiveKeys $live).Count -eq 0)
foreach ($k in $live) { Update-EvaluatedTimestamp -State $stS -Key $k -Now $t0.AddMinutes(1) }
$lw2 = Get-LaunchWaitStarved -EvaluatedState $stS -LiveKeys $live -Now $t0.AddMinutes(1) -Threshold $six
Check "a W-2c refresh does not reset launch-wait starvation" ($lw2.Count -eq 2)

Write-Host "digest — 起動待ち飢餓 section"
$dg = New-DailyDigest -QuarantineState @{} -EvaluatedState $stS -HeadsByProject @{} -ControlByProject @{} -Now $t0 `
    -LiveKeys $live -LaunchWaitStarved $lw -LaunchWaitThreshold $six -Budget 1950
Check "section header carries the count and the threshold" ($dg -match '起動待ち飢餓 \(LAUNCH 判定のまま 6h 以上起動されていない\): 2 件')
Check "rows list the keys, oldest first" ($dg.IndexOf('  p/T-old ') -gt 0 -and $dg.IndexOf('  p/T-old ') -lt $dg.IndexOf('  p/T-edge '))
Check "summary line counts it" ($dg -match '/ 起動待ち 2 /')
Check "飢餓 (evaluation) section is still there, separately" ($dg -match '飢餓 \(24h 以上評価されていない\): 0 件')
$dg0 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} -Now $t0 -LiveKeys @()
Check "0 件 still renders the section" ($dg0 -match '起動待ち飢餓 .*: 0 件')
$many = @(0..59 | ForEach-Object { [PSCustomObject]@{ key = ("spirrow-mindwire/T-launch-wait-uniform-{0:D2}" -f $_); age = [TimeSpan]::FromHours(30) } })
$dgMany = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} -Now $t0 `
    -LiveKeys @() -LaunchWaitStarved $many -Budget 1950
Check "60 rows still fit the budget" ($dgMany.Length -le 1950) "len=$($dgMany.Length)"
Check "and the overflow is counted" ($dgMany -match '\+\d+ 件（省略）')

# =============================================================================================
Write-Host "wiring — the wrapper's dispatch loop calls the lib (the simulation above is not a copy)"
$spawn = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.InvocationOperator -eq 'Ampersand' -and $n.CommandElements[0].Extent.Text -eq '$inner' }, $true))
$loop = $spawn[0].Parent
while ($null -ne $loop -and -not ($loop -is [System.Management.Automation.Language.ForEachStatementAst])) { $loop = $loop.Parent }
Check "dispatch loop found" ($null -ne $loop)
$calls = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true) | ForEach-Object { $_.GetCommandName() })
foreach ($fnName in 'Get-SweepLane', 'Request-LaunchAdmission', 'Complete-LaunchAttempt', 'Clear-LaunchWait', 'Get-PostRunAction') {
    Check "dispatch loop calls $fnName" ($calls -contains $fnName)
}
$admIdx = $loop.Body.Extent.Text.IndexOf('Request-LaunchAdmission')
$commitIdx = $loop.Body.Extent.Text.IndexOf('Invoke-HeadSkipCommitLaunch')
$spawnIdx = $loop.Body.Extent.Text.IndexOf('& $inner')
$clearIdx = $loop.Body.Extent.Text.IndexOf('Clear-LaunchWait')
Check "admission is checked before commit-launch" (($admIdx -gt 0) -and ($admIdx -lt $commitIdx))
Check "the wait clears after commit-launch and before the spawn" (($clearIdx -gt $commitIdx) -and ($clearIdx -lt $spawnIdx))
# PR #406 gate round 2: Invoke-SimTick is a skeleton of the dispatch loop, so a control-flow guard
# that exists only in the wrapper (for example `if ($didWork) { continue }` at the top of the body)
# would be invisible to the simulation and could silently cut the lanes short. The pins below close
# that gap on the REAL loop's AST:
#   (a) $didWork is never READ inside the dispatch loop. It is only assigned there, and its single
#       reader is the ALL-CANDIDATES-IDLE summary after the loop.
#   (b) the loop's own `break` statements (nearest enclosing loop = the dispatch loop) are exactly
#       the seven exits the design names: time-budget, kill-unconfirmed (conductor exit 7, PR #407
#       W-3), k-budget-hit, undeclared-verdict, the role-lane post-run break,
#       inflight-mark-unwritable (T-role-exit-leaves-clone-off-default-branch PR-B, msg-8844: the
#       in-flight ledger could not be written, so nothing may launch), and turn-isolation-stop
#       (ADR-2026-10-09-23 unit 2a wiring, msg-9439: exit 10 is host-wide, so the tick stops
#       launching). Adding one forces this test to be revisited.
#   (b''') the turn-isolation-stop break sits under an `if` on `$TurnIsolationStopExitCode`, so it
#       fires only on exit 10 and cannot widen into a general failure break.
#   (b'') the inflight-mark-unwritable break sits under an `if` on the mark's `ok`, so it fires only
#       when the ledger write failed.
#   (b') the kill-unconfirmed break sits under an `if` on `$ConductorKillUnconfirmedExitCode`, so it
#       fires only on exit 7 and cannot widen into a general failure break.
#   (c) the post-run break sits under an `if` that calls Get-PostRunAction, so whether a worked run
#       ends the sweep is decided by the lib function the simulation exercises.
function Get-NearestLoop {
    param($Node)
    $p = $Node.Parent
    while ($null -ne $p -and -not ($p -is [System.Management.Automation.Language.LoopStatementAst] -or
                                   $p -is [System.Management.Automation.Language.ForEachStatementAst])) { $p = $p.Parent }
    return $p
}
$didWorkReads = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.VariablePath.UserPath -eq 'didWork' -and -not ($n.Parent -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Parent.Left -eq $n) }, $true))
Check "(a) `$didWork is never read inside the dispatch loop" ($didWorkReads.Count -eq 0) "reads at line(s) $(($didWorkReads | ForEach-Object { $_.Extent.StartLineNumber }) -join ',')"
$ownBreaks = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.BreakStatementAst] }, $true) |
    Where-Object { (Get-NearestLoop $_) -eq $loop })
Check "(b) the dispatch loop has exactly 7 own break exits" ($ownBreaks.Count -eq 7) "found $($ownBreaks.Count) at line(s) $(($ownBreaks | ForEach-Object { $_.Extent.StartLineNumber }) -join ',')"
$killBreak = @($ownBreaks | Where-Object {
    $p = $_.Parent; $found = $false
    while ($null -ne $p -and $p -ne $loop) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst] -and
            $p.Clauses[0].Item1.Extent.Text -match '\$ConductorKillUnconfirmedExitCode') { $found = $true; break }
        $p = $p.Parent
    }
    $found })
Check "(b') the kill-unconfirmed break is governed by `$ConductorKillUnconfirmedExitCode" ($killBreak.Count -eq 1)
$postRunBreak = @($ownBreaks | Where-Object {
    $p = $_.Parent; $found = $false
    while ($null -ne $p -and $p -ne $loop) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst] -and
            $p.Clauses[0].Item1.Extent.Text -match 'Get-PostRunAction') { $found = $true; break }
        $p = $p.Parent
    }
    $found })
Check "(c) the worked-run break is governed by Get-PostRunAction" ($postRunBreak.Count -eq 1)
$markBreak = @($ownBreaks | Where-Object {
    $p = $_.Parent; $found = $false
    while ($null -ne $p -and $p -ne $loop) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst] -and
            $p.Clauses[0].Item1.Extent.Text -match '^-not \$mark\.ok$') { $found = $true; break }
        $p = $p.Parent
    }
    $found })
Check "(b'') the inflight-mark-unwritable break is governed by the mark's ok" ($markBreak.Count -eq 1)
$isolationBreak = @($ownBreaks | Where-Object {
    $p = $_.Parent; $found = $false
    while ($null -ne $p -and $p -ne $loop) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst] -and
            $p.Clauses[0].Item1.Extent.Text -eq '$code -eq $TurnIsolationStopExitCode') { $found = $true; break }
        $p = $p.Parent
    }
    $found })
Check "(b''') the turn-isolation-stop break is governed by `$TurnIsolationStopExitCode" ($isolationBreak.Count -eq 1)
$orderAssign = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq '$candidates' -and $n.Right.Extent.Text -like 'Get-OrderedSweepCandidates*' }, $true))
Check "the loop's `$candidates is the ordered list" ($orderAssign.Count -eq 1 -and $orderAssign[0].Extent.StartOffset -lt $loop.Extent.StartOffset)
$runTopCalls = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true) | ForEach-Object { $_.GetCommandName() })
foreach ($fnName in 'Resolve-SweepBudgets', 'Update-LaunchWaitFromVerdicts', 'Get-LaunchWaitStarved', 'Test-GateAdmissionInvariant') {
    Check "wrapper calls $fnName" ($runTopCalls -contains $fnName)
}

# =============================================================================================
# Gate-only slice (PR-B, Bohr msg-6313 §1′ / msg-6316): a gate-lane launch passes --gate-only, so the
# conductor stops before the implementer's turn and that turn waits in the role lane instead.
Write-Host "gate-only slice — lane arguments"
Check "gate lane gets --gate-only" ((@(Get-ConductorLaneArgs -Lane 'gate') -join ' ') -eq '--gate-only')
Check "role lane gets nothing" (@(Get-ConductorLaneArgs -Lane 'role').Count -eq 0)
Check "a non-launch lane gets nothing" (@(Get-ConductorLaneArgs -Lane 'none').Count -eq 0)

Write-Host "gate-only slice — wiring (only the gate-lane launch carries the flag)"
$laneArgCalls = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.GetCommandName() -eq 'Get-ConductorLaneArgs' }, $true))
Check "dispatch loop calls Get-ConductorLaneArgs exactly once" ($laneArgCalls.Count -eq 1)
Check "and passes it the loop's own lane (-Lane `$lane)" ($laneArgCalls.Count -eq 1 -and $laneArgCalls[0].Extent.Text -match '-Lane\s+\$lane\b')
$laneAppend = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq '$laneArgs' -and $n.Operator -eq 'Equals' -and $n.Right.Extent.Text -match 'Get-ConductorLaneArgs' }, $true))
Check "its result is (re-)assigned to its own `$laneArgs on every candidate, not appended" ($laneAppend.Count -eq 1)
Check "before the conductor is spawned" ($laneAppend.Count -eq 1 -and $laneAppend[0].Extent.StartOffset -lt $spawn[0].Extent.StartOffset)
Check "and the spawn splats it" (@($spawn[0].CommandElements | Where-Object { $_.Extent.Text -eq '@laneArgs' }).Count -eq 1)
$stallAppend = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq '$stallArgs' -and $n.Right.Extent.Text -match 'Get-ConductorLaneArgs' }, $true))
Check "lane arguments never go into `$stallArgs" ($stallAppend.Count -eq 0)
$wrapperText = Get-Content -LiteralPath $sweepScript -Raw
$innerText = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor.ps1') -Raw
Check "the wrapper never spells --gate-only itself (the lib decides)" (-not $wrapperText.Contains('--gate-only'))
Check "a hand run (deploy/run-conductor.ps1) never adds --gate-only" (-not $innerText.Contains('--gate-only'))

# Six simulated hours of wall-clock with gate candidates arriving all the time. Durations come from
# the §0 measurement (msg-6312): a gate review ~200s, the implementer turn after it ~500s, a role
# turn ~300s. Without the slice the gate run carries the implementer turn (700s); with it the gate
# run is 200s and the implementer turn comes back next tick as a role-lane LAUNCH, queued by
# launch_wait_since like any other. The scheduling is the real lib, through Invoke-SimTick.
function Invoke-SliceSim {
    param([bool]$Slice, [int]$Horizon = 21600, [int]$GateEvery = 900, [int]$RoleEvery = 1200)
    $pending = [ordered]@{}    # key -> @{ kind = 'gate'|'role'; since = seconds; seconds = run length; orig = 'role'|'impl' }
    $arrivals = [System.Collections.ArrayList]::new()
    for ($s = 0; $s -lt $Horizon; $s += $GateEvery) { [void]$arrivals.Add(@{ at = $s; key = "p/T-g$s"; kind = 'gate' }) }
    foreach ($i in 0..3) { [void]$arrivals.Add(@{ at = 0; key = "p/T-r0-$i"; kind = 'role' }) }
    for ($s = $RoleEvery; $s -lt $Horizon; $s += $RoleEvery) { [void]$arrivals.Add(@{ at = $s; key = "p/T-r$s"; kind = 'role' }) }
    $arrivals = @($arrivals | Sort-Object { $_.at })
    $next = 0; $T = 0.0; $state = @{}
    $roleWaits = @(); $implWaits = @()
    while ($T -lt $Horizon) {
        while ($next -lt $arrivals.Count -and $arrivals[$next].at -le $T) {
            $a = $arrivals[$next]; $next++
            $pending[$a.key] = @{ kind = $a.kind; since = [double]$a.at; seconds = $(if ($a.kind -eq 'gate') { 200 } else { 300 }); orig = 'role' }
        }
        if ($pending.Count -eq 0) { $T += 60; continue }
        $cands = @($pending.Keys | ForEach-Object { New-Cand $_ })
        $verdicts = @{}
        foreach ($k in $pending.Keys) { $verdicts[$k] = New-Verdict -Token $(if ($pending[$k].kind -eq 'gate') { 'pr-review' } else { 'heisenberg' }) }
        $dur = @{}
        foreach ($k in $pending.Keys) {
            $p = $pending[$k]
            $dur[$k] = if ($p.kind -eq 'gate' -and -not $Slice) { 700 } else { $p.seconds }
        }
        $r = Invoke-SimTick -Candidates $cands -Verdicts $verdicts -State $state -Now $t0.AddSeconds($T) -PreLoop 10 `
            -RunSeconds { param($k) $dur[$k] }.GetNewClosure()
        $clock = $T + 10
        foreach ($k in $r.launched) {
            $p = $pending[$k]
            $end = $clock + $dur[$k]
            if ($p.kind -eq 'gate') {
                $pending.Remove($k)
                if ($Slice) { $pending[$k] = @{ kind = 'role'; since = $end; seconds = 500; orig = 'impl' } }
            }
            else {
                if ($p.orig -eq 'impl') { $implWaits += ($clock - $p.since) } else { $roleWaits += ($clock - $p.since) }
                $pending.Remove($k)
            }
            $clock = $end
        }
        $T = if ($r.launched.Count -gt 0) { $clock } else { $T + 60 }
    }
    $stillWaiting = @($pending.Values | Where-Object { $_.kind -eq 'role' -and $_.orig -eq 'role' } | ForEach-Object { $Horizon - $_.since })
    $allRole = @($roleWaits) + $stillWaiting
    return @{
        role_max = ($allRole | Measure-Object -Maximum).Maximum
        role_done = $roleWaits.Count
        impl_max = $(if ($implWaits.Count) { ($implWaits | Measure-Object -Maximum).Maximum } else { 0 })
        impl_done = $implWaits.Count
    }
}
Write-Host "gate-only slice — simulation (6h, a gate candidate every 15 min)"
$before = Invoke-SliceSim -Slice $false
$after = Invoke-SliceSim -Slice $true
Write-Host ("  before: role wait max {0:N0}s over {1} role turns" -f $before.role_max, $before.role_done)
Write-Host ("  after:  role wait max {0:N0}s over {1} role turns; implementer turns {2}, wait max {3:N0}s" -f $after.role_max, $after.role_done, $after.impl_done, $after.impl_max)
Check "the longest role-lane wait shrinks with the slice" ($after.role_max -lt $before.role_max) "before=$($before.role_max) after=$($after.role_max)"
Check "more role turns complete with the slice" ($after.role_done -gt $before.role_done) "before=$($before.role_done) after=$($after.role_done)"
Check "sliced implementer turns do get launched from the role lane" ($after.impl_done -gt 0)

# =============================================================================================
# Summon (T-human-call-priority-interrupt PR-2). Spec: Bohr msg-6755 (v1.6) — lane 0, held-by-summon,
# the summon_yield record and Update-SummonYield — with msg-6747 (I-SY1..I-SY4), msg-6749 (v1.3
# tests), msg-6751 (v1.4 single lifecycle), msg-6753 (v1.5 I-SY5 tests) and msg-6800 (v1.7 contract).
# The two shared fixtures under tests/data/summon/ are run here and by tests/test_conductor_summon.py.
$summonData = Join-Path $repoRoot 'tests/data/summon'

# A fixture value's raw JSON text ($null when the property is absent), read with System.Text.Json so
# nothing is date-converted — the same reason the probe hands the value over as a string.
function Get-RawJsonProp {
    param([System.Text.Json.JsonElement]$Element, [string]$Name)
    foreach ($p in $Element.EnumerateObject()) { if ($p.Name -eq $Name) { return $p.Value.GetRawText() } }
    return $null
}

Write-Host "summon — active_summon contract fixture (shared with pytest)"
$contractDoc = [System.Text.Json.JsonDocument]::Parse((Get-Content -LiteralPath (Join-Path $summonData 'active_summon_contract.json') -Raw))
$contractCases = 0
foreach ($case in $contractDoc.RootElement.GetProperty('cases').EnumerateArray()) {
    $contractCases++
    $name = $case.GetProperty('name').GetString()
    $payload = $case.GetProperty('payload')
    $r = ConvertFrom-ActiveSummonJson -Json (Get-RawJsonProp -Element $payload -Name 'active_summon')
    $expect = $case.GetProperty('expect')
    $kind = $expect.GetProperty('kind').GetString()
    $ok = $r.kind -eq $kind
    if ($ok -and $kind -eq 'valid') {
        # -ceq: PowerShell's -eq ignores case, which would hide a case-folding parser.
        $ok = $r.thread_id -ceq $expect.GetProperty('thread_id').GetString() -and
              $r.by -ceq $expect.GetProperty('by').GetString() -and
              $r.since -eq (ConvertFrom-SummonSince -Value $expect.GetProperty('since').GetString())
    }
    Check "contract: $name -> $kind" $ok "got kind=$($r.kind) thread=$($r.thread_id) since=$($r.since)"
}
Check "contract fixture has cases" ($contractCases -ge 10)
Check "a since that ConvertFrom-Json would turn into a [datetime] still reads as the contract says" (
    (ConvertFrom-ActiveSummonJson -Json '{"thread_id":"T","since":"2026-10-09T01:02:03","by":"h"}').kind -eq 'malformed')

Write-Host "summon — summon_yield_decision fixture (shared with pytest)"
$decisionDoc = [System.Text.Json.JsonDocument]::Parse((Get-Content -LiteralPath (Join-Path $summonData 'summon_yield_decision.json') -Raw))
foreach ($case in $decisionDoc.RootElement.GetProperty('cases').EnumerateArray()) {
    $name = $case.GetProperty('name').GetString()
    $own = ConvertFrom-ActiveSummonJson -Json (Get-RawJsonProp -Element $case -Name 'own')
    $owner = ConvertFrom-ActiveSummonJson -Json (Get-RawJsonProp -Element $case -Name 'owner')
    $ownerProject = $case.GetProperty('owner_project'); $ownerProject = if ("$($ownerProject.ValueKind)" -eq 'Null') { $null } else { $ownerProject.GetString() }
    $exp = $case.GetProperty('expect_yield_to'); $exp = if ("$($exp.ValueKind)" -eq 'Null') { $null } else { $exp.GetString() }
    $got = Get-SummonYieldDecision -Project $case.GetProperty('project').GetString() -ThreadId $case.GetProperty('thread_id').GetString() `
        -OwnSummon $own -OwnerProject $ownerProject -OwnerSummon $owner
    Check "decision: $name -> $(if ($exp) { $exp } else { 'none' })" ($got -eq $exp) "got '$got'"
}

Write-Host "summon — digest lines (PR-3, Bohr msg-6965 items 1, 2 and 4; wording fixed in the fixture)"
function ConvertTo-FixtureMap {
    param([System.Text.Json.JsonElement]$Element, [scriptblock]$Value)
    $m = @{}
    foreach ($p in $Element.EnumerateObject()) { $m[$p.Name] = & $Value $p.Value }
    return $m
}
$digestDoc = [System.Text.Json.JsonDocument]::Parse((Get-Content -LiteralPath (Join-Path $summonData 'digest_lines.json') -Raw -Encoding utf8))
foreach ($case in $digestDoc.RootElement.GetProperty('cases').EnumerateArray()) {
    $name = $case.GetProperty('name').GetString()
    $controls = ConvertTo-FixtureMap -Element $case.GetProperty('controls') -Value { param($v) @{ desired_state = 'RUN'; active_summon_json = $v.GetRawText() } }
    $byKey = ConvertTo-FixtureMap -Element $case.GetProperty('summon_by_key') -Value {
        param($v)
        $d = @{ kind = 'none'; yield_to = $null; owner_project = $null; since = $null; malformed_project = $null }
        foreach ($f in $v.EnumerateObject()) { $d[$f.Name] = $f.Value.GetString() }
        $d
    }
    $disps = ConvertTo-FixtureMap -Element $case.GetProperty('dispositions') -Value { param($v) $v.GetString() }
    $evaluated = ConvertTo-FixtureMap -Element $case.GetProperty('records') -Value {
        param($v)
        @{ summon_yield = @{ main_sha_at_yield = 'a'; yielded_at = '2026-10-24T00:00:00.0000000Z'
                             summon_threads = @($v.EnumerateArray() | ForEach-Object { $_.GetString() }) } }
    }
    $now = (ConvertFrom-SummonSince -Value $case.GetProperty('now').GetString())
    $want = @($case.GetProperty('want').EnumerateArray() | ForEach-Object { $_.GetString() })
    $got = @(Get-SummonDigestLines -ControlByProject $controls -SummonByKey $byKey -Dispositions $disps -EvaluatedState $evaluated -Now $now)
    $same = ($got.Count -eq $want.Count)
    for ($i = 0; $same -and $i -lt $want.Count; $i++) { $same = ($got[$i] -ceq $want[$i]) }
    if (-not $same) { Write-Host "    got:  $($got -join ' | ')"; Write-Host "    want: $($want -join ' | ')" }
    Check "digest lines: $name" $same
}
$digestDoc.Dispose()
$t0 = [datetime]::new(2026, 10, 24, 12, 0, 0, [DateTimeKind]::Utc)
Check "elapsed: a `$null since is said, not computed (Einstein's PR-3 advisory)" ((Format-SummonElapsed -Since $null -Now $t0) -ceq '経過時間不明')
Check "elapsed: a since that is not a [datetime] is said, not computed" ((Format-SummonElapsed -Since 'yesterday' -Now $t0) -ceq '経過時間不明')
Check "elapsed: a since in the future (clock skew) is under an hour, not negative" ((Format-SummonElapsed -Since $t0.AddHours(2) -Now $t0) -ceq '経過 1 時間未満')
Check "elapsed: whole hours, floored" ((Format-SummonElapsed -Since $t0.AddMinutes(-150) -Now $t0) -ceq '経過 2 時間')
$manyControls = @{}
foreach ($i in 1..7) { $manyControls["P$i"] = @{ active_summon_json = '{"thread_id": 1}' } }
$many = @(Get-SummonDigestLines -ControlByProject $manyControls -SummonByKey @{} -Dispositions @{} -EvaluatedState @{} -Now $t0)
Check "digest lines are bounded: 5 lines and one +N 件 line" ($many.Count -eq 6 -and $many[5] -ceq '  +2 件')
Check "digest lines with nothing passed in are empty, not an error" (@(Get-SummonDigestLines -ControlByProject $null -SummonByKey $null -Dispositions $null -EvaluatedState $null -Now $t0).Count -eq 0)

Write-Host "summon — Update-SummonYield (I-SY5, v1.6 signature; paths (a) and (b) in one table)"
$tNow = [datetime]::new(2026, 10, 9, 3, 0, 0, [DateTimeKind]::Utc)
function New-SY { param([string]$Sha, [string[]]$Threads) @{ main_sha_at_yield = $Sha; yielded_at = '2026-10-09T01:00:00.0000000Z'; summon_threads = $Threads } }
function Format-SY { param($E) if ($null -eq $E) { 'none' } else { "$($E.main_sha_at_yield)[$($E.summon_threads -join ',')]" } }
$syTable = @(
    @{ n = '(a) first yield, no record: created at the post-run SHA';      e = $null;                 d = $false; y = 'S1'; sha = 'c'; want = 'c[S1]' }
    @{ n = '(b) first held-by-summon, no record: created';                  e = $null;                 d = $false; y = 'S';  sha = 'c'; want = 'c[S]' }
    @{ n = '(a) then (b) to another Summon: SHA kept, appended';            e = (New-SY 'a' @('S1')); d = $false; y = 'S2'; sha = 'c'; want = 'a[S1,S2]' }
    @{ n = '(b) then (a) to another Summon: same';                          e = (New-SY 'a' @('S2')); d = $false; y = 'S1'; sha = 'c'; want = 'a[S2,S1]' }
    @{ n = 'the same Summon again: no duplicate, SHA kept';                 e = (New-SY 'a' @('S1')); d = $false; y = 'S1'; sha = 'c'; want = 'a[S1]' }
    @{ n = 'delivered then yielded again: only the new wait remains';      e = (New-SY 'a' @('S1')); d = $true;  y = 'S2'; sha = 'c'; want = 'c[S2]' }
    @{ n = 'yielded before delivering: the first SHA is kept';              e = (New-SY 'a' @('S1')); d = $false; y = 'S2'; sha = 'c'; want = 'a[S1,S2]' }
    @{ n = 'delivered only: removed';                                       e = (New-SY 'a' @('S1')); d = $true;  y = $null; sha = 'c'; want = 'none' }
    @{ n = 'neither: kept as it was';                                       e = (New-SY 'a' @('S1')); d = $false; y = $null; sha = 'c'; want = 'a[S1]' }
    @{ n = 'no record, nothing happened: still none';                       e = $null;                 d = $false; y = $null; sha = 'c'; want = 'none' }
    @{ n = 'SHA unreadable on create: unknown';                             e = $null;                 d = $false; y = 'S1'; sha = $null; want = 'unknown[S1]' }
)
foreach ($row in $syTable) {
    $got = Update-SummonYield -Entry $row.e -Delivered $row.d -YieldTo $row.y -MainSha $row.sha -Now $tNow
    Check "Update-SummonYield: $($row.n)" ((Format-SY $got) -eq $row.want) "got $(Format-SY $got)"
}
$created = Update-SummonYield -Entry $null -Delivered $false -YieldTo 'S1' -MainSha 'c' -Now $tNow
Check "a created record carries yielded_at" ($created.yielded_at -eq $tNow.ToString('o'))
$roundTrip = (@{ k = @{ summon_yield = (New-SY 'a' @('S1')) } } | ConvertTo-Json -Depth 5 | ConvertFrom-Json)
$rtEntry = ConvertTo-SummonYieldEntry -Entry $roundTrip.k.summon_yield
Check "a record read back from JSON (yielded_at as [datetime], one-element array) normalises" (
    (Format-SY $rtEntry) -eq 'a[S1]' -and $rtEntry.yielded_at -like '2026-10-09T01:00:00*')
Check "Test-SummonYieldNeedsSha: only when a record is created" (
    (Test-SummonYieldNeedsSha -Entry $null -Delivered $false -YieldTo 'S') -and
    (Test-SummonYieldNeedsSha -Entry (New-SY 'a' @('S1')) -Delivered $true -YieldTo 'S2') -and
    -not (Test-SummonYieldNeedsSha -Entry (New-SY 'a' @('S1')) -Delivered $false -YieldTo 'S2') -and
    -not (Test-SummonYieldNeedsSha -Entry $null -Delivered $true -YieldTo $null))

Write-Host "summon — the stop line (Get-SummonStopFields, StopReason.ps1)"
$sl = 'conductor stopped: reason=summon_yield rounds=1 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=m2'
$f = Get-SummonStopFields -Output @('noise', "$sl yield_to=S2 resume_notice=delivered")
Check "delivered and yield_to on one line are both read" ($f.delivered -and $f.yield_to -eq 'S2')
$f = Get-SummonStopFields -Output @("$sl yield_to=S1")
Check "yield_to alone" (-not $f.delivered -and $f.yield_to -eq 'S1')
$f = Get-SummonStopFields -Output @('conductor stopped: reason=none rounds=1 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=m3 resume_notice=delivered')
Check "delivered alone" ($f.delivered -and $null -eq $f.yield_to)
$f = Get-SummonStopFields -Output @('conductor stopped: reason=hold rounds=0 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=None')
Check "neither" (-not $f.delivered -and $null -eq $f.yield_to)
$f = Get-SummonStopFields -Output @('crashed before any stop line')
Check "no stop line reads as neither (the record is kept)" (-not $f.delivered -and $null -eq $f.yield_to)
$f = Get-SummonStopFields -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=m3 yield_to=X')
Check "yield_to is read only on reason=summon_yield" ($null -eq $f.yield_to)

# The wrapper's two record paths, as a skeleton calling the SAME lib functions in the SAME order the
# dispatch loop does (the wiring pins below check the loop still does). The conductor is a stub
# that returns the stop line it is given; $Sha is the clone's origin/main at that moment.
function Invoke-SummonSimLaunch {
    param([hashtable]$State, [string]$Key, [string]$Sha, [string]$StopLine)
    $entry = Get-SummonYieldEntry -EvaluatedState $State -Key $Key
    $passed = @(Get-ResumeNoticeArgs -Entry $entry -MainSha $Sha)
    $sf = Get-SummonStopFields -Output @('...', $StopLine)
    if ($sf.delivered -or $sf.yield_to) {
        $before = Get-SummonYieldEntry -EvaluatedState $State -Key $Key
        $after = Update-SummonYield -Entry $before -Delivered $sf.delivered -YieldTo $sf.yield_to -MainSha $Sha -Now $tNow
        Set-SummonYieldEntry -EvaluatedState $State -Key $Key -Entry $after
    }
    return , $passed
}
function Invoke-SummonSimHeld {
    param([hashtable]$State, [string]$Key, [string]$YieldTo, [string]$Sha)
    $e = Get-SummonYieldEntry -EvaluatedState $State -Key $Key
    Set-SummonYieldEntry -EvaluatedState $State -Key $Key -Entry (
        Update-SummonYield -Entry $e -Delivered $false -YieldTo $YieldTo -MainSha $Sha -Now $tNow)
}
function Get-SimRecord { param([hashtable]$State, [string]$Key) Format-SY (Get-SummonYieldEntry -EvaluatedState $State -Key $Key) }
function Join-Args { param($A) ($A -join ' ') }
$stop = { param([string]$Reason, [string]$Extra = '') ("conductor stopped: reason=$Reason rounds=1 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=m9" + $Extra) }
$k = 'p/T-x'

Write-Host "summon — end to end through a stub conductor (v1.3 / v1.4 / v1.5 / I-SY1)"
# (a) first: the launched run yields.
$st = @{ $k = @{ first_seen_at = 'x' } }
$a0 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'a' -StopLine (& $stop 'summon_yield' ' yield_to=S1')
Check "(a) first: no notice arguments on a launch without a record" ($a0.Count -eq 0)
Check "(a) first: the record is {a,[S1]}" ((Get-SimRecord $st $k) -eq 'a[S1]')
Check "(a) first: other row fields kept" ($st[$k].first_seen_at -eq 'x')
# then (b) for three ticks while main moves: SHA never moves (I-SY1), S2 appended once (I-SY2).
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S2' -Sha 'b1'
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S2' -Sha 'b2'
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S2' -Sha 'b3'
Check "(a)->(b) x3 with main moving: SHA is still the first one, S2 once" ((Get-SimRecord $st $k) -eq 'a[S1,S2]')
# (a) again (yields to S1 again): no duplicate, SHA kept.
[void](Invoke-SummonSimLaunch -State $st -Key $k -Sha 'b4' -StopLine (& $stop 'summon_yield' ' yield_to=S1'))
Check "(a) twice: no duplicate Summon, SHA kept" ((Get-SimRecord $st $k) -eq 'a[S1,S2]')
# released: the launch passes a..now; a stop with no delivered keeps the record (at least once).
$a1 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'c' -StopLine (& $stop 'hold')
Check "release: the launch passes the summons and a..<now>" ((Join-Args $a1) -eq '--resume-notice-summons S1,S2 --resume-notice-main-range a..c')
Check "no delivered on the stop line: the record stays" ((Get-SimRecord $st $k) -eq 'a[S1,S2]')
$a2 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'd' -StopLine (& $stop 'none' ' resume_notice=delivered')
Check "next launch: the same a, up to the current SHA" ((Join-Args $a2) -eq '--resume-notice-summons S1,S2 --resume-notice-main-range a..d')
Check "delivered: the record is removed" ((Get-SimRecord $st $k) -eq 'none')
$a3 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'd' -StopLine (& $stop 'none')
Check "after delivery: no notice arguments any more" ($a3.Count -eq 0)

# (b) first, then (a): same record shape.
$st = @{}
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S2' -Sha 'a'
[void](Invoke-SummonSimLaunch -State $st -Key $k -Sha 'b' -StopLine (& $stop 'summon_yield' ' yield_to=S1'))
Check "(b) then (a): first SHA kept, both Summons" ((Get-SimRecord $st $k) -eq 'a[S2,S1]')

# v1.4: the empty range is passed too, and only delivered removes the record.
$st = @{}
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S1' -Sha 'a'
$e1 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'a' -StopLine (& $stop 'hold')
Check "empty range: still passed (a..a)" ((Join-Args $e1) -eq '--resume-notice-summons S1 --resume-notice-main-range a..a')
Check "empty range, stopped before the first turn (no delivered): kept" ((Get-SimRecord $st $k) -eq 'a[S1]')
$e2 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'c' -StopLine (& $stop 'empty_thread')
Check "main moved to c meanwhile: the next launch passes a..c" ((Join-Args $e2) -eq '--resume-notice-summons S1 --resume-notice-main-range a..c')
$st = @{}
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S1' -Sha 'a'
[void](Invoke-SummonSimLaunch -State $st -Key $k -Sha 'a' -StopLine (& $stop 'none' ' resume_notice=delivered'))
Check "empty range and delivered: removed" ((Get-SimRecord $st $k) -eq 'none')

# v1.5: delivered and yielded again in one run -> exactly one new record, at the post-run SHA.
$st = @{}
Invoke-SummonSimHeld -State $st -Key $k -YieldTo 'S1' -Sha 'a'
[void](Invoke-SummonSimLaunch -State $st -Key $k -Sha 'c' -StopLine (& $stop 'summon_yield' ' yield_to=S2 resume_notice=delivered'))
Check "delivered + yielded: only the new wait remains {c,[S2]}" ((Get-SimRecord $st $k) -eq 'c[S2]')
$j = $st | ConvertTo-Json -Depth 5 | ConvertFrom-Json -AsHashtable
Check "and evaluated.json would hold exactly one summon_yield record" (@($j.Values | Where-Object { $_.ContainsKey('summon_yield') }).Count -eq 1)
$v2 = Invoke-SummonSimLaunch -State $st -Key $k -Sha 'e' -StopLine (& $stop 'none' ' resume_notice=delivered')
Check "the next launch after release passes c..<now>" ((Join-Args $v2) -eq '--resume-notice-summons S2 --resume-notice-main-range c..e')

Write-Host "summon — Get-SummonDisposition"
function New-Ctl { param([string]$Json) [PSCustomObject]@{ desired_state = 'run'; active_summon_json = $Json } }
$sumJson = { param($t, $since = '2026-10-09T01:00:00Z') "{`"thread_id`":`"$t`",`"since`":`"$since`",`"by`":`"h`"}" }
$cA = [PSCustomObject]@{ key = 'A/T-x'; project = 'A'; thread_id = 'T-x'; repo_dir = 'C:\r1' }
$cS = [PSCustomObject]@{ key = 'A/S1'; project = 'A'; thread_id = 'S1'; repo_dir = 'C:\r1' }
$cB = [PSCustomObject]@{ key = 'B/T-y'; project = 'B'; thread_id = 'T-y'; repo_dir = 'C:\r1' }
$pr = @{ 'C:\r1' = @{ predicted_resource = 'github.com/o/r1'; reason = '' } }
$om = @{ 'github.com/o/r1' = 'A' }
$ctl = @{ A = (New-Ctl (& $sumJson 'S1')); B = (New-Ctl $null) }
Check "a same-project bystander is held by the Summon" ((Get-SummonDisposition -Candidate $cA -ControlByProject $ctl -PredictedResourceByRepoDir $pr -OwnerMap $om).yield_to -eq 'S1')
$dS = Get-SummonDisposition -Candidate $cS -ControlByProject $ctl -PredictedResourceByRepoDir $pr -OwnerMap $om
Check "the Summon itself is 'summoned' with its since" ($dS.kind -eq 'summoned' -and $dS.since -eq (ConvertFrom-SummonSince '2026-10-09T01:00:00Z'))
$dB = Get-SummonDisposition -Candidate $cB -ControlByProject $ctl -PredictedResourceByRepoDir $pr -OwnerMap $om
Check "another project writing to the Summon project's repository is held" ($dB.kind -eq 'yield' -and $dB.yield_to -eq 'S1')
Check "and its owner project is handed to the conductor" ((@(Get-SummonOwnerArgs -Disposition $dB) -join ' ') -eq '--summon-owner-project A')
Check "no owner argument when the owner is the candidate's own project" (@(Get-SummonOwnerArgs -Disposition $dS).Count -eq 0)
$dB2 = Get-SummonDisposition -Candidate $cB -ControlByProject $ctl -PredictedResourceByRepoDir $null -OwnerMap $om
Check "resource unresolved: fail-open (not held, no owner)" ($dB2.kind -eq 'none' -and $null -eq $dB2.owner_project)
$dBad = Get-SummonDisposition -Candidate $cA -ControlByProject @{ A = (New-Ctl '{"thread_id":"S1"}') } -PredictedResourceByRepoDir $pr -OwnerMap $om
Check "a malformed active_summon holds the candidate (fail-safe)" ($dBad.kind -eq 'malformed' -and $dBad.malformed_project -eq 'A')
$dNo = Get-SummonDisposition -Candidate $cA -ControlByProject @{ A = $null } -PredictedResourceByRepoDir $pr -OwnerMap $om
Check "a failed control probe is no Summon (fail-open; the conductor enforces)" ($dNo.kind -eq 'none')
$dOld = Get-SummonDisposition -Candidate $cA -ControlByProject @{ A = [PSCustomObject]@{ desired_state = 'run' } } -PredictedResourceByRepoDir $pr -OwnerMap $om
Check "a probe row without the field (older probe) is no Summon" ($dOld.kind -eq 'none')

Write-Host "summon — lane 0"
$lv = New-Verdict -Token 'heisenberg'; $gv = New-Verdict -Token 'pr-review'
Check "a summoned LAUNCH is lane 'summon'" ((Get-SweepLane -Verdict $lv -Summon $dS) -eq 'summon')
Check "a summoned pr-review head is lane 'summon' too, so not --gate-only" ((Get-SweepLane -Verdict $gv -Summon $dS) -eq 'summon' -and @(Get-ConductorLaneArgs -Lane 'summon').Count -eq 0)
Check "a held-by-summon LAUNCH is not a launch (block 1)" ((Get-SweepLane -Verdict $lv -Summon @{ kind = 'yield'; yield_to = 'S1' }) -eq 'none')
Check "a summoned DEFER stays 'none'" ((Get-SweepLane -Verdict (New-Verdict -Decision 'defer') -Summon $dS) -eq 'none')
Check "no Summon read: lanes as before" ((Get-SweepLane -Verdict $gv) -eq 'gate' -and (Get-SweepLane -Verdict $lv -Summon @{ kind = 'none' }) -eq 'role')
$oc = @((New-Cand 'p/T-g'), (New-Cand 'p/T-r'), (New-Cand 'p/S-late'), (New-Cand 'p/T-held'), (New-Cand 'q/S-early'))
$ov = @{ 'p/T-g' = $gv; 'p/T-r' = $lv; 'p/S-late' = $lv; 'p/T-held' = $lv; 'q/S-early' = $gv }
$os = @{
    'p/S-late' = @{ kind = 'summoned'; since = (ConvertFrom-SummonSince '2026-10-09T02:00:00Z') }
    'q/S-early' = @{ kind = 'summoned'; since = (ConvertFrom-SummonSince '2026-10-09T01:00:00Z') }
    'p/T-held' = @{ kind = 'yield'; yield_to = 'S-late' }
}
$ordered = @(Get-OrderedSweepCandidates -Candidates $oc -Verdicts $ov -EvaluatedState @{} -Now $tNow -SummonByKey $os | ForEach-Object { $_.key })
Check "order: held first (block 1), then lane 0 oldest since first, then gate, then role" (
    ($ordered -join ',') -eq 'p/T-held,q/S-early,p/S-late,p/T-g,p/T-r') "got $($ordered -join ',')"
$sch = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
$adm = Request-LaunchAdmission -Scheduler $sch -Lane 'summon' -Key 'q/S-early' -TickElapsed 100 -LoopElapsed 90
Check "lane 0 is admitted on the tick budget alone (gate budget already spent)" ($adm.admit -and $adm.reason -eq 'summon')
Check "and does not use up the first-gate exception" (-not $sch.first_gate_evaluated)
Complete-LaunchAttempt -Scheduler $sch -Lane 'summon' -Outcome 'launched'
Check "a lane-0 launch counts as neither a gate nor a role launch" ($sch.summon_launched -eq 1 -and $sch.gate_launched -eq 0 -and $sch.role_launched -eq 0)
$adm2 = Request-LaunchAdmission -Scheduler $sch -Lane 'summon' -Key 'p/S-late' -TickElapsed 130 -LoopElapsed 120
Check "lane 0 still stops at the tick budget" (-not $adm2.admit -and $adm2.scope -eq 'break')
Check "a worked lane-0 run does not break the sweep" ((Get-PostRunAction -Lane 'summon' -Rounds 3) -eq 'continue')
$sch3 = New-LaunchScheduler -LaunchBudgetSeconds 120 -GateBudgetSeconds 60
[void](Request-LaunchAdmission -Scheduler $sch3 -Lane 'summon' -Key 's' -TickElapsed 1 -LoopElapsed 0); Complete-LaunchAttempt -Scheduler $sch3 -Lane 'summon' -Outcome 'launched'
[void](Request-LaunchAdmission -Scheduler $sch3 -Lane 'gate' -Key 'g' -TickElapsed 2 -LoopElapsed 1); Complete-LaunchAttempt -Scheduler $sch3 -Lane 'gate' -Outcome 'launched'
[void](Request-LaunchAdmission -Scheduler $sch3 -Lane 'role' -Key 'r' -TickElapsed 3 -LoopElapsed 2)
Check "the gate-before-role invariant still holds with lane 0 in front" ($null -eq (Test-GateAdmissionInvariant -Scheduler $sch3 -GateCandidateCount 1))

Write-Host "summon — wiring (the wrapper's loop calls the lib in the order the simulation above does)"
$loopCalls = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true))
$updateCalls = @($loopCalls | Where-Object { $_.GetCommandName() -eq 'Update-SummonYield' })
Check "the loop calls Update-SummonYield exactly twice (paths (a) and (b)), and nothing else writes the record" (
    $updateCalls.Count -eq 2 -and @($loopCalls | Where-Object { $_.GetCommandName() -eq 'Set-SummonYieldEntry' }).Count -eq 2)
Check "path (b) passes -Delivered `$false" (@($updateCalls | Where-Object { $_.Extent.Text -match '-Delivered\s+\$false' }).Count -eq 1)
$stopFieldCalls = @($loopCalls | Where-Object { $_.GetCommandName() -eq 'Get-SummonStopFields' })
Check "path (a) reads the stop line with Get-SummonStopFields, after the spawn" (
    $stopFieldCalls.Count -eq 1 -and $stopFieldCalls[0].Extent.StartOffset -gt $spawn[0].Extent.StartOffset)
$resumeCalls = @($loopCalls | Where-Object { $_.GetCommandName() -eq 'Get-ResumeNoticeArgs' })
Check "the resume notice arguments are built before the spawn" ($resumeCalls.Count -eq 1 -and $resumeCalls[0].Extent.StartOffset -lt $spawn[0].Extent.StartOffset)
Check "and the spawn splats `$summonArgs" (@($spawn[0].CommandElements | Where-Object { $_.Extent.Text -eq '@summonArgs' }).Count -eq 1)
$summonArgsAssign = @($loop.Body.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq '$summonArgs' -and $n.Operator -eq 'Equals' }, $true))
Check "`$summonArgs is re-assigned on every candidate" ($summonArgsAssign.Count -eq 1)
Check "the ordered list is built with the Summon dispositions" ($orderAssign.Count -eq 1 -and $orderAssign[0].Right.Extent.Text -match '-SummonByKey\s+\$summonByKey')
$digestCall = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'New-DailyDigest' }, $true))
# T-daily-digest-over-discord-limit-drops-body: the digest is rendered more than once (whole-body
# budget, then smaller if the split overflows), so its arguments are evaluated once into
# $digestArgs and splatted into the one New-DailyDigest call site. The pin follows them there.
$digestArgsAssign = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq '$digestArgs' }, $true))
Check "the daily digest is given the Summon lines from Get-SummonDigestLines (PR-3)" (
    $digestCall.Count -eq 1 -and @($digestCall[0].CommandElements | Where-Object { $_.Extent.Text -eq '@digestArgs' }).Count -eq 1 -and
    $digestArgsAssign.Count -eq 1 -and
    $digestArgsAssign[0].Right.Extent.Text -match 'SummonLines\s*=\s*\(Get-SummonDigestLines ' -and
    $digestArgsAssign[0].Right.Extent.Text -match '-SummonByKey\s+\$summonByKey' -and $digestArgsAssign[0].Right.Extent.Text -match '-Dispositions\s+\$dispositions')
Check "the wrapper never spells the resume flags itself (the lib decides)" (-not $wrapperText.Contains('--resume-notice-') -and -not $wrapperText.Contains('--summon-owner-project'))

# =============================================================================================
# Role-lane alternation (T-role-lane-starves-under-one-launch-per-tick, design v4: Bohr msg-12268
# §1, msg-12270 §1-§2, msg-12272 §1-§2). (i)-(vii) are the design's test list. Every tick reads the
# saved class back from a JSON "disk" (a string, ConvertTo-Json / Get-JsonState-shaped round trip),
# so a value that was not written cannot leak into the next tick through memory.
Write-Host "role-lane alternation — order, state transitions, and the saved value read back each tick"
function New-ShortVerdict { [PSCustomObject]@{ decision = 'launch'; token = 'heisenberg'; reason = 'test'; turn_class = 'short' } }
function New-NormalVerdict { [PSCustomObject]@{ decision = 'launch'; token = 'heisenberg'; reason = 'test'; turn_class = 'normal' } }
function Read-RoleDisk {
    param([hashtable]$Disk)
    if ($null -eq $Disk.json) { return @{} }
    try {
        $o = $Disk.json | ConvertFrom-Json
        if ($o -isnot [PSCustomObject]) { return @{} }
        $h = @{}; foreach ($p in $o.PSObject.Properties) { $h[$p.Name] = $p.Value }; return $h
    } catch { return @{} }   # Get-JsonState: unreadable -> empty
}
# One tick: the dispatch loop with the role-class read / order / rewrite / save, as the wrapper does.
function Invoke-SimRoleTick {
    param(
        [array]$Candidates, [hashtable]$Verdicts, [hashtable]$State, [datetime]$Now, [hashtable]$Disk,
        [int]$LaunchBudget = 120, [double]$PreLoop = 10,
        [scriptblock]$RunSeconds = { param($k) 1 },
        [scriptblock]$Rounds = { param($k) 1 },
        [scriptblock]$LeaseOk = { param($k) $true },
        [scriptblock]$WriteFails = { $false }
    )
    $logs = [System.Collections.ArrayList]::new()
    Update-LaunchWaitFromVerdicts -EvaluatedState $State -Verdicts $Verdicts -Now $Now
    $cls0 = ConvertTo-RoleClassState (Read-RoleDisk $Disk)
    $ordered = Get-OrderedSweepCandidates -Candidates $Candidates -Verdicts $Verdicts -EvaluatedState $State -Now $Now -LastServedRoleClass $cls0
    $sched = New-LaunchScheduler -LaunchBudgetSeconds $LaunchBudget -GateBudgetSeconds 60
    $t = $PreLoop; $launched = @(); $worked = $null; $roleOrder = @(); $cur = $cls0
    foreach ($c in $ordered) {
        $v = if ($Verdicts.ContainsKey($c.key)) { $Verdicts[$c.key] } else { $null }
        $lane = Get-SweepLane -Verdict $v
        if ($lane -eq 'none') { continue }
        if ($lane -eq 'role') { $roleOrder += $c.key }
        $adm = Request-LaunchAdmission -Scheduler $sched -Lane $lane -Key $c.key -TickElapsed $t -LoopElapsed ($t - $PreLoop)
        if (-not $adm.admit) { if ($adm.scope -eq 'break') { break }; continue }
        if (-not (& $LeaseOk $c.key)) { Complete-LaunchAttempt -Scheduler $sched -Lane $lane -Outcome 'lease-busy'; $t += 0.5; continue }
        Complete-LaunchAttempt -Scheduler $sched -Lane $lane -Outcome 'launched'
        Clear-LaunchWait -EvaluatedState $State -Key $c.key
        $launched += $c.key
        $t += (& $RunSeconds $c.key)
        $rnd = & $Rounds $c.key
        $tc = Get-SweepTurnClass -Verdict $v
        if ($rnd -gt 0 -and $lane -eq 'role') { $worked = $c.key }
        $step = Get-RoleClassTransition -Current $cur -TickStart $cls0 -Lane $lane -Rounds $rnd -TurnClass $tc
        if ($step.Save) {
            $fail = & $WriteFails
            $ok = Save-RoleClassState -Value $step.Value -Write { param($st) if ($fail) { throw 'disk full' }; $Disk.json = ($st | ConvertTo-Json) } `
                -Log { param($m) [void]$logs.Add($m) }
            if ($ok) { $cur = $step.Value }
        }
        if ((Get-PostRunAction -Lane $lane -Rounds $rnd) -eq 'break') { break }
    }
    return @{ launched = $launched; worked = $worked; state_read = $cls0; roleOrder = $roleOrder; logs = $logs; sched = $sched
              state_after = (ConvertTo-RoleClassState (Read-RoleDisk $Disk)) }
}
# Two short (s1, s2) and two normal (n1, n2) candidates that are LAUNCH every tick, so both classes
# always have a workable candidate. A gate candidate is added where a test needs one.
$cAlt = @((New-Cand 'p/T-n1'), (New-Cand 'p/T-s1'), (New-Cand 'p/T-n2'), (New-Cand 'p/T-s2'))
$vAlt = @{ 'p/T-n1' = (New-NormalVerdict); 'p/T-n2' = (New-NormalVerdict); 'p/T-s1' = (New-ShortVerdict); 'p/T-s2' = (New-ShortVerdict) }
function Get-Cls { param([string]$k) if ($k -like '*-s*') { 'short' } else { 'normal' } }

# Verdict reading: only an exact `short` is short.
Check "turn class: short / normal / missing / garbage" (
    (Get-SweepTurnClass -Verdict (New-ShortVerdict)) -eq 'short' -and (Get-SweepTurnClass -Verdict (New-NormalVerdict)) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict (New-Verdict)) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict ([PSCustomObject]@{ decision = 'launch'; turn_class = 'SHORT' })) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict $null) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict @{ turn_class = 'short' }) -eq 'short' -and
    (Get-SweepTurnClass -Verdict @{ turn_class = 'normal' }) -eq 'normal')
# PR #703 gate round 1 finding 2: interpolation would read ["short"] as "short".
$arrJson = '{"decision":"launch","turn_class":["short"]}' | ConvertFrom-Json
Check "turn class: a non-string turn_class (array, number, object) is normal" (
    (Get-SweepTurnClass -Verdict $arrJson) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict ([PSCustomObject]@{ decision = 'launch'; turn_class = @('short') })) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict @{ decision = 'launch'; turn_class = @('short') }) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict @{ decision = 'launch'; turn_class = ,@('short') }) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict ('{"turn_class":{"x":"short"}}' | ConvertFrom-Json)) -eq 'normal' -and
    (Get-SweepTurnClass -Verdict ('{"turn_class":1}' | ConvertFrom-Json)) -eq 'normal')

# PR #703 gate round 1 finding 3: short_duration_gt_600s counts a role-lane short run strictly over 600 s.
Check "short duration: 600 s is not over; 600.5 / 601 are; normal class, gate and Summon lanes never count" (
    -not (Test-ShortDurationOver -Lane 'role' -TurnClass 'short' -ElapsedSeconds 600) -and
    (Test-ShortDurationOver -Lane 'role' -TurnClass 'short' -ElapsedSeconds 600.5) -and
    (Test-ShortDurationOver -Lane 'role' -TurnClass 'short' -ElapsedSeconds 601) -and
    -not (Test-ShortDurationOver -Lane 'role' -TurnClass 'short' -ElapsedSeconds 10) -and
    -not (Test-ShortDurationOver -Lane 'role' -TurnClass 'normal' -ElapsedSeconds 9000) -and
    -not (Test-ShortDurationOver -Lane 'gate' -TurnClass 'short' -ElapsedSeconds 9000) -and
    -not (Test-ShortDurationOver -Lane 'summon' -TurnClass 'short' -ElapsedSeconds 9000))

# (i) state normal -> short first; (ii) state short -> normal first.
$stA = @{}
$ordN = @((Get-OrderedSweepCandidates -Candidates $cAlt -Verdicts $vAlt -EvaluatedState $stA -Now $t0 -LastServedRoleClass 'normal') | ForEach-Object { $_.key }) -join ','
Check "(i) state normal: short (oldest first) then normal" ($ordN -eq 'p/T-s1,p/T-s2,p/T-n1,p/T-n2') "got=$ordN"
$ordS = @((Get-OrderedSweepCandidates -Candidates $cAlt -Verdicts $vAlt -EvaluatedState $stA -Now $t0 -LastServedRoleClass 'short') | ForEach-Object { $_.key }) -join ','
Check "(ii) state short: normal (oldest first) then short" ($ordS -eq 'p/T-n1,p/T-n2,p/T-s1,p/T-s2') "got=$ordS"
$stOld = @{ 'p/T-s2' = @{ launch_wait_since = $t0.AddHours(-2).ToString('o') } }
$ordW = @((Get-OrderedSweepCandidates -Candidates $cAlt -Verdicts $vAlt -EvaluatedState $stOld -Now $t0 -LastServedRoleClass 'normal') | ForEach-Object { $_.key }) -join ','
Check "(i) inside a class, oldest launch_wait_since first" ($ordW -eq 'p/T-s2,p/T-s1,p/T-n1,p/T-n2') "got=$ordW"
# With only one class queued, the saved value cannot put the other class first: that class goes
# first on every tick (PR #703 gate round 3 finding 1, the single-class case of the guarantee).
$cOneN = @((New-Cand 'p/T-n1'), (New-Cand 'p/T-n2'))
$ordOneN = @((Get-OrderedSweepCandidates -Candidates $cOneN -Verdicts $vAlt -EvaluatedState @{} -Now $t0 -LastServedRoleClass 'normal') | ForEach-Object { $_.key }) -join ','
Check "single class: only normals queued under state normal, normal still goes first" ($ordOneN -eq 'p/T-n1,p/T-n2') "got=$ordOneN"
$cOneS = @((New-Cand 'p/T-s1'), (New-Cand 'p/T-s2'))
$ordOneS = @((Get-OrderedSweepCandidates -Candidates $cOneS -Verdicts $vAlt -EvaluatedState @{} -Now $t0 -LastServedRoleClass 'short') | ForEach-Object { $_.key }) -join ','
Check "single class: only shorts queued under state short, short still goes first" ($ordOneS -eq 'p/T-s1,p/T-s2') "got=$ordOneS"

# (iii) both classes wait for 6 ticks, a role works every tick: normal works at least 3 times, and
# no two worked ticks in a row are both short.
$diskA = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stA = @{}; $seq = @()
for ($i = 0; $i -lt 6; $i++) {
    $r = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stA -Now $t0.AddMinutes($i) -Disk $diskA
    $seq += (Get-Cls $r.worked)
}
$normals = @($seq | Where-Object { $_ -eq 'normal' }).Count
$twoShort = $false; for ($i = 1; $i -lt $seq.Count; $i++) { if ($seq[$i] -eq 'short' -and $seq[$i - 1] -eq 'short') { $twoShort = $true } }
Check "(iii) 6 worked ticks: normal worked >= 3, never two short in a row" ($normals -ge 3 -and -not $twoShort) "seq=$($seq -join ',')"

# (iii') short works; a gate spends the budget (no role works); normal must go first next; repeat.
$cAltG = @($cAlt) + @(New-Cand 'p/T-gate')
$vAltG = $vAlt.Clone(); $vAltG['p/T-gate'] = New-Verdict -Token 'pr-review'
$vNoGate = $vAlt
$diskB = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stB = @{}; $okB = $true; $detailB = @()
for ($rep = 0; $rep -lt 2; $rep++) {
    $base = $rep * 4
    $r1 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vNoGate -State $stB -Now $t0.AddMinutes($base) -Disk $diskB
    if ((Get-Cls $r1.worked) -ne 'short' -or $r1.state_after -ne 'short') { $okB = $false; $detailB += "t1:$($r1.worked)/$($r1.state_after)" }
    $r2 = Invoke-SimRoleTick -Candidates $cAltG -Verdicts $vAltG -State $stB -Now $t0.AddMinutes($base + 1) -Disk $diskB -RunSeconds { param($k) if ($k -eq 'p/T-gate') { 500 } else { 1 } }
    if ($null -ne $r2.worked -or $r2.state_after -ne 'short') { $okB = $false; $detailB += "t2:$($r2.worked)/$($r2.state_after)" }
    $r3 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vNoGate -State $stB -Now $t0.AddMinutes($base + 2) -Disk $diskB
    if ((Get-Cls $r3.roleOrder[0]) -ne 'normal' -or (Get-Cls $r3.worked) -ne 'normal' -or $r3.state_after -ne 'normal') { $okB = $false; $detailB += "t3:$($r3.roleOrder[0])/$($r3.worked)/$($r3.state_after)" }
    $r4 = Invoke-SimRoleTick -Candidates $cAltG -Verdicts $vAltG -State $stB -Now $t0.AddMinutes($base + 3) -Disk $diskB -RunSeconds { param($k) if ($k -eq 'p/T-gate') { 500 } else { 1 } }
    if ($null -ne $r4.worked -or $r4.state_after -ne 'normal') { $okB = $false; $detailB += "t4:$($r4.worked)/$($r4.state_after)" }
}
Check "(iii') short / gate-only / normal-first / gate-only, twice: the gate-only ticks keep the state, normal progresses" $okB ($detailB -join ' ')

# (iii'') state normal; the first short ends rounds=0; the next candidate (short s2) ... then a
# normal works: the state is that worker's class, and the next tick puts short first.
$diskC = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stC = @{}
$rC = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stC -Now $t0 -Disk $diskC -Rounds { param($k) if ($k -like '*-s*') { 0 } else { 1 } }
Check "(iii'') shorts tried first end rounds=0, then a normal works; the state is rewritten to normal" (
    ($rC.launched -join ',') -eq 'p/T-s1,p/T-s2,p/T-n1' -and $rC.worked -eq 'p/T-n1' -and $rC.state_after -eq 'normal') "launched=$($rC.launched -join ',') state=$($rC.state_after)"
$rC2 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stC -Now $t0.AddMinutes(1) -Disk $diskC
Check "(iii'') next tick reads normal back and puts short first" ($rC2.state_read -eq 'normal' -and (Get-Cls $rC2.roleOrder[0]) -eq 'short') "read=$($rC2.state_read) first=$($rC2.roleOrder[0])"

# (iii''') the state is kept when no role works: budget spent, no candidate, gate / Summon only,
# not launched (lease-busy). All rounds=0 is the one no-work case that moves it: the class that
# went first yields (PR #703 gate round 1 finding 1; see the starvation test below).
$diskD = @{ json = (@{ last_served_role_class = 'short' } | ConvertTo-Json) }
$stD = @{}
$rD1 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stD -Now $t0 -Disk $diskD -PreLoop 200
$rD2 = Invoke-SimRoleTick -Candidates @() -Verdicts @{} -State $stD -Now $t0.AddMinutes(1) -Disk $diskD
$rD3 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stD -Now $t0.AddMinutes(2) -Disk $diskD -LeaseOk { param($k) $false }
$rD4 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stD -Now $t0.AddMinutes(3) -Disk $diskD -Rounds { param($k) 0 }
Check "(iii''') budget spent / no candidate / not launched keep the state" (
    $rD1.state_after -eq 'short' -and $rD2.state_after -eq 'short' -and $rD3.state_after -eq 'short' -and
    $null -eq $rD1.worked -and $null -eq $rD3.worked)
Check "(iii''') all rounds=0 under state short: normal went first and yields (state normal), no worker" (
    $null -eq $rD4.worked -and $rD4.state_after -eq 'normal') "after=$($rD4.state_after)"
function Test-Step { param($r, $v, $save) ($r.Value -ceq $v -or ($null -eq $r.Value -and $null -eq $v)) -and $r.Save -eq $save }
Check "(iii''') transition table: gate / Summon keep; worked role rewrites; zero-round yields only for the class that went first" (
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'gate' -Rounds 3 -TurnClass 'normal') 'short' $false) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'summon' -Rounds 3 -TurnClass 'normal') 'short' $false) -and
    (Test-Step (Get-RoleClassTransition -Current $null -TickStart $null -Lane 'gate' -Rounds 1 -TurnClass 'short') $null $false) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'role' -Rounds 1 -TurnClass 'normal') 'normal' $true) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'role' -Rounds 1 -TurnClass 'short') 'short' $true) -and
    (Test-Step (Get-RoleClassTransition -Current $null -TickStart $null -Lane 'role' -Rounds 1 -TurnClass 'short') 'short' $true) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'role' -Rounds 0 -TurnClass 'normal') 'normal' $true) -and
    (Test-Step (Get-RoleClassTransition -Current 'normal' -TickStart 'normal' -Lane 'role' -Rounds 0 -TurnClass 'short') 'short' $true) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'short' -Lane 'role' -Rounds 0 -TurnClass 'short') 'short' $false) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'normal' -Lane 'role' -Rounds 0 -TurnClass 'short') 'short' $false) -and
    (Test-Step (Get-RoleClassTransition -Current 'short' -TickStart 'normal' -Lane 'role' -Rounds 0 -TurnClass 'normal') 'short' $false) -and
    (Test-Step (Get-RoleClassTransition -Current $null -TickStart $null -Lane 'role' -Rounds 0 -TurnClass 'short') $null $false) -and
    (Test-Step (Get-RoleClassTransition -Current $null -TickStart 'medium' -Lane 'role' -Rounds 0 -TurnClass 'normal') $null $false))

# PR #703 gate round 1 finding 1: state normal, one short candidate that spends the whole budget
# (130 s of a 120 s budget) for zero rounds every tick, and one waiting normal. Before the yield the
# short kept first place forever and the normal never launched. Now: tick 1 the short goes first and
# yields; tick 2 the normal goes first and launches.
$cSt = @((New-Cand 'p/T-s1'), (New-Cand 'p/T-n1'))
$vSt = @{ 'p/T-s1' = (New-ShortVerdict); 'p/T-n1' = (New-NormalVerdict) }
$diskS = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stS = @{}; $nLaunches = 0; $detS = @()
for ($i = 0; $i -lt 6; $i++) {
    $rS = Invoke-SimRoleTick -Candidates $cSt -Verdicts $vSt -State $stS -Now $t0.AddMinutes($i) -Disk $diskS `
        -RunSeconds { param($k) if ($k -eq 'p/T-s1') { 130 } else { 130 } } -Rounds { param($k) 0 }
    if ($rS.launched -contains 'p/T-n1') { $nLaunches++ }
    $detS += "$($rS.state_read)>$($rS.launched -join '+')>$($rS.state_after)"
}
# PR #703 gate round 2 finding 3: the exact per-tick sequence, not an aggregate count (an aggregate
# accepted short,short,short,normal,normal,normal).
$wantS = @('normal>p/T-s1>short', 'short>p/T-n1>normal', 'normal>p/T-s1>short', 'short>p/T-n1>normal',
           'normal>p/T-s1>short', 'short>p/T-n1>normal')
Check "starvation: a budget-spending zero-round short does not keep first place; the first launch alternates s1,n1 every tick" (
    $nLaunches -eq 3 -and ($detS -join ' ') -ceq ($wantS -join ' ')) ($detS -join ' ')
$rS1 = Invoke-SimRoleTick -Candidates $cSt -Verdicts $vSt -State @{} -Now $t0 -Disk @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) } `
    -RunSeconds { param($k) 130 } -Rounds { param($k) 0 }
Check "starvation: tick 1 launches only the short, which yields (state short read back)" (
    ($rS1.launched -join ',') -eq 'p/T-s1' -and $rS1.state_after -eq 'short') "launched=$($rS1.launched -join ',') after=$($rS1.state_after)"
$diskY = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$rY = Invoke-SimRoleTick -Candidates $cSt -Verdicts $vSt -State @{} -Now $t0 -Disk $diskY -RunSeconds { param($k) 130 } -Rounds { param($k) 0 } -WriteFails { $true }
Check "starvation: a failed yield save is logged and the tick goes on; the disk keeps normal" (
    @($rY.logs | Where-Object { $_ -like 'sweep.role_class_state.write_failed*' }).Count -eq 1 -and $rY.state_after -eq 'normal')

# PR #703 gate round 2 finding 1 (fix_cut): the guarantee is on SERVED ticks. Three candidates: s1
# (short, works), n1 (normal, the oldest normal, spends 130 s of the 120 s budget for zero rounds) and
# n2 (normal, works). From state normal: s1 works; n1 goes first and yields (n2 not reached); s1
# works again -- two short WORKED ticks around a zero-round yield, which the narrowed guarantee allows
# -- and on the next tick normal goes first again and n2 (now the oldest normal) works. Neither class
# goes first on two served ticks in a row; the saved value is read back from disk every tick.
$cY3 = @((New-Cand 'p/T-n1'), (New-Cand 'p/T-n2'), (New-Cand 'p/T-s1'))
$vY3 = @{ 'p/T-n1' = (New-NormalVerdict); 'p/T-n2' = (New-NormalVerdict); 'p/T-s1' = (New-ShortVerdict) }
$diskY3 = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stY3 = @{}; $detY3 = @()
for ($i = 0; $i -lt 4; $i++) {
    $rY3 = Invoke-SimRoleTick -Candidates $cY3 -Verdicts $vY3 -State $stY3 -Now $t0.AddMinutes($i) -Disk $diskY3 `
        -RunSeconds { param($k) if ($k -eq 'p/T-n1') { 130 } else { 1 } } -Rounds { param($k) if ($k -eq 'p/T-n1') { 0 } else { 1 } }
    $detY3 += "$($rY3.state_read)>$($rY3.launched -join '+')>$(if ($rY3.worked) { $rY3.worked } else { '-' })>$($rY3.state_after)"
}
$wantY3 = @('normal>p/T-s1>p/T-s1>short', 'short>p/T-n1>->normal', 'normal>p/T-s1>p/T-s1>short', 'short>p/T-n2>p/T-n2>normal')
Check "yield: three candidates -- served ticks alternate the first class; a zero-round yield may sit between two short worked ticks; n2 works next" (
    ($detY3 -join ' ') -ceq ($wantY3 -join ' ')) ($detY3 -join ' ')

# (iv) a gate is attempted before a short role turn (short is a role turn: same admission, same invariant).
$diskE = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$rE = Invoke-SimRoleTick -Candidates $cAltG -Verdicts $vAltG -State @{} -Now $t0 -Disk $diskE
Check "(iv) the gate goes before the short role turn, and the gate-before-role invariant holds" (
    $rE.launched[0] -eq 'p/T-gate' -and (Get-Cls $rE.launched[1]) -eq 'short' -and
    $null -eq (Test-GateAdmissionInvariant -Scheduler $rE.sched -GateCandidateCount 1)) "launched=$($rE.launched -join ',')"
$rE2 = Invoke-SimRoleTick -Candidates $cAltG -Verdicts $vAltG -State @{} -Now $t0 -Disk $diskE -PreLoop 200
Check "(iv) with the tick budget spent, the short role turn is refused like any role turn" ($rE2.launched.Count -eq 0)

# (v) a worked short run breaks the sweep: one worked role per tick.
Check "(v) a short role run that did work breaks; one role launched" ((Get-Cls $rE.launched[1]) -eq 'short' -and $rE.launched.Count -eq 2)

# (vi) missing / unknown / corrupt state -> the old order (the older normal before the newer short);
# then the first worked role writes a valid value.
$cVi = @((New-Cand 'p/T-s1'), (New-Cand 'p/T-n1'))
$vVi = @{ 'p/T-s1' = (New-ShortVerdict); 'p/T-n1' = (New-NormalVerdict) }
$okVi = $true; $detVi = @()
foreach ($json in @($null, (@{ last_served_role_class = 'medium' } | ConvertTo-Json), '{not json', '[1,2]', (@{ last_served_role_class = 3 } | ConvertTo-Json))) {
    $diskF = @{ json = $json }
    $stF = @{ 'p/T-n1' = @{ launch_wait_since = $t0.AddHours(-1).ToString('o') }; 'p/T-s1' = @{ launch_wait_since = $t0.ToString('o') } }
    $rF = Invoke-SimRoleTick -Candidates $cVi -Verdicts $vVi -State $stF -Now $t0 -Disk $diskF
    if ($null -ne $rF.state_read -or $rF.roleOrder[0] -ne 'p/T-n1' -or $rF.state_after -ne 'normal') { $okVi = $false; $detVi += "[$json] read=$($rF.state_read) first=$($rF.roleOrder[0]) after=$($rF.state_after)" }
}
Check "(vi) missing / unknown value / bad JSON / non-object / non-string: old order, then a valid value is saved" $okVi ($detVi -join ' ')

# (vii) a failed save: logged, the tick goes on, the old value orders the next tick (short again),
# and once a save succeeds the alternation is back.
$diskG = @{ json = (@{ last_served_role_class = 'normal' } | ConvertTo-Json) }
$stG = @{}
$rG1 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stG -Now $t0 -Disk $diskG -WriteFails { $true }
Check "(vii) tick 1: short worked, the save failed and was logged, the tick did not throw, disk still normal" (
    (Get-Cls $rG1.worked) -eq 'short' -and @($rG1.logs | Where-Object { $_ -like 'sweep.role_class_state.write_failed*' }).Count -eq 1 -and
    $rG1.state_after -eq 'normal') "worked=$($rG1.worked) logs=$($rG1.logs -join '|') after=$($rG1.state_after)"
$rG2 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stG -Now $t0.AddMinutes(1) -Disk $diskG
Check "(vii) tick 2: the stale normal puts short first again; this save succeeds -> short" (
    (Get-Cls $rG2.roleOrder[0]) -eq 'short' -and (Get-Cls $rG2.worked) -eq 'short' -and $rG2.state_after -eq 'short' -and $rG2.logs.Count -eq 0)
$rG3 = Invoke-SimRoleTick -Candidates $cAlt -Verdicts $vAlt -State $stG -Now $t0.AddMinutes(2) -Disk $diskG
Check "(vii) tick 3: read back short, normal goes first and works: alternation restored" (
    $rG3.state_read -eq 'short' -and (Get-Cls $rG3.roleOrder[0]) -eq 'normal' -and (Get-Cls $rG3.worked) -eq 'normal' -and $rG3.state_after -eq 'normal')

# Observation helper: oldest wait per class over role-lane candidates only.
$stH = @{ 'p/T-s1' = @{ launch_wait_since = $t0.AddMinutes(-30).ToString('o') }; 'p/T-n1' = @{ launch_wait_since = $t0.AddHours(-2).ToString('o') }
          'p/T-gate' = @{ launch_wait_since = $t0.AddHours(-9).ToString('o') } }
$ow = Get-RoleClassOldestWait -Candidates $cAltG -Verdicts $vAltG -EvaluatedState $stH -Now $t0
Check "oldest wait per class: short 30m, normal 2h, the gate is not counted" ($ow.short.TotalMinutes -eq 30 -and $ow.normal.TotalHours -eq 2)

Write-Host "role-lane alternation — wiring (the wrapper reads, orders, rewrites and saves as simulated)"
$wrapperTextRC = Get-Content -LiteralPath $sweepScript -Raw
Check "the wrapper orders the role lane with the saved class" ($wrapperTextRC -match 'Get-OrderedSweepCandidates[^\r\n]*`\r?\n[^\r\n]*-LastServedRoleClass \$roleClassState')
Check "the wrapper reads the class through ConvertTo-RoleClassState (Get-JsonState)" ($wrapperTextRC.Contains('ConvertTo-RoleClassState (Get-JsonState -Path $roleClassStatePath)'))
Check "the wrapper asks Get-RoleClassTransition after every launched run, before the worked branch, and saves only on .Save" (
    $wrapperTextRC -match "(?s)Get-RoleClassTransition -Current \`$roleClassCurrent -TickStart \`$roleClassState.{0,200}if \(\`$roleClassStep\.Save\) \{.{0,120}Save-RoleClassState.{0,400}if \(\`$verdict\.rounds -gt 0\) \{")
Check "the wrapper decides no transition itself (no second predicate around the lib call)" (
    -not $wrapperTextRC.Contains('Get-NextRoleClassState'))
Check "the wrapper counts short_duration_gt_600s through Test-ShortDurationOver, before the worked branch (zero-round runs count)" (
    $wrapperTextRC -match "(?s)Test-ShortDurationOver -Lane \`$lane -TurnClass \`$turnClass.{0,200}\`$shortOver600\+\+.{0,800}if \(\`$verdict\.rounds -gt 0\) \{")
Check "the per-tick role-class observation line is logged" ($wrapperTextRC.Contains('role-class: state={0} worked={1} short_launched={2} short_duration_gt_600s={3}'))

Write-Host ""
if ($script:failures -gt 0) { Write-Host "$($script:failures) FAILURE(S)"; exit 1 }
Write-Host "all launch-fairness checks passed"
exit 0
