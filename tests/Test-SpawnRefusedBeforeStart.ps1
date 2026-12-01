# Regression guard for the sweep's spawn-refused-before-start handling (deploy/run-conductor-scheduled.ps1).
#
# T-naysayer-attestation-preflight-counts-toward-stall, design v2.1 (Bohr msg-10329 v1 / msg-10331 v2 /
# msg-10333 v2.1, go Einstein), changed by Takahito's ruling of 2026-12-02: when mindwire-loop exits
# $SpawnRefusedBeforeStartExitCode (the run's first spawn was refused before anything of the role
# started) the wrapper must:
#   * revert the LAUNCH commit, so such runs never build launches_same_head up to STALLED;
#   * treat the run as a launch DEFERRAL, like exits 11 / 13: no quarantine, retry-pending untouched,
#     no per-thread notice; record the refusal in state\spawn-refused.json with a growing delay
#     (5, 10, then every 15 min) and skip the candidate until then;
#   * only when the revert FAILED, keep the generic exit-1 path (retry, then quarantine), whose notice
#     says no role started AND that the run was counted (PR #626 gate round 1, objection 2).
# The incident replayed at the end is 2026-12-01 (T-duplicate-dispatch-onto-one-thread-has-no-detector,
# msg-10503). Functions are lifted out of the sweep script's AST (dot-sourcing would run the sweep); the
# inline loop is pinned structurally on the AST, and the driver applies exactly the calls those checks pin.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw "deploy/run-conductor-scheduled.ps1 does not parse" }

$script:RetryEventsCap = 500
function Write-Log { param([string]$Message) }

$functions = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in 'ConvertTo-RetryIso', 'ConvertTo-UtcInstant', 'Add-RetryEvent', 'New-RetryPendingRecord',
                  'Register-CandidateFailure', 'Get-SpawnRefusedPayload', 'Get-SpawnRefusedBeforeStartNote',
                  'ConvertTo-SpawnRefusedState', 'Update-SpawnRefusedDeferral', 'Test-SpawnRefusedWaiting',
                  'Test-RefSnapshotEpisodeOver', 'Test-SpawnRefusedEpisodeOver', 'Remove-SpawnRefusedNotCandidates') {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} — expected '{1}', got '{2}'" -f $Name, $Expected, $Actual) }
}

function Get-ScriptValue {
    param([string]$Var)
    $a = $ast.FindAll({ param($n)
            $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
            $n.Left.Extent.Text -eq $Var }, $true) | Select-Object -First 1
    if (-not $a) { throw "$Var is not assigned in the sweep script" }
    return $a.Right.Extent.Text
}

# --- constants ----------------------------------------------------------------------------------------
$SpawnRefusedBeforeStartExitCode = [int](Get-ScriptValue '$SpawnRefusedBeforeStartExitCode')
Check 'SpawnRefusedBeforeStartExitCode is 15 (1-14 taken)' 15 $SpawnRefusedBeforeStartExitCode
$SpawnRefusedRetryBase = Invoke-Expression (Get-ScriptValue '$SpawnRefusedRetryBase')
$SpawnRefusedRetryCap = Invoke-Expression (Get-ScriptValue '$SpawnRefusedRetryCap')
Check 'first retry after 5 min' 5 $SpawnRefusedRetryBase.TotalMinutes
Check 'retry delay capped at 15 min (Takahito 2026-12-02)' 15 $SpawnRefusedRetryCap.TotalMinutes
foreach ($v in '$GitSyncDeferredExitCode', '$RefSnapshotUnrecordedExitCode', '$DirtyCloneExitCode',
               '$PreflightDeferredExitCode', '$PreflightRefusedExitCode') {
    Set-Variable -Name $v.TrimStart('$') -Value ([int](Get-ScriptValue $v))
}

# --- the payload and the fallback notice line (gate round 1, objection 2) -----------------------------
$row = @{ role = 'naysayer'; exc_type = 'NaysayerSdkSpawnRefusedError'; detail = 'preflight attestation failed' } | ConvertTo-Json -Compress
$out15 = @('Traceback (most recent call last):', "MINDWIRE_SPAWN_REFUSED_PAYLOAD $row")
$payload = Get-SpawnRefusedPayload -Output $out15
Check 'payload role' 'naysayer' $payload.role
Check 'payload exc_type' 'NaysayerSdkSpawnRefusedError' $payload.exc_type
Check 'unreadable payload -> exc_type unknown' 'unknown' (Get-SpawnRefusedPayload -Output @('MINDWIRE_SPAWN_REFUSED_PAYLOAD {bad')).exc_type
$note = Get-SpawnRefusedBeforeStartNote -Output $out15 -RevertError 'head_skip revert-launch exited 1: record moved'
Check 'note says no role was started' $true ($note -like '*どの role も起動していません*')
Check 'note names the exception type and role' $true ($note -like '*NaysayerSdkSpawnRefusedError role=naysayer*')
Check 'objection 2: note says the run WAS counted' $true ($note -like '*launches_same_head に数えられています*')
Check 'objection 2: note never claims it was not counted' $false ($note -like '*数えていません*')
Check 'note carries the revert error' $true ($note -like '*record moved*')

# --- the deferral record and its backoff --------------------------------------------------------------
$t0 = [datetime]::new(2026, 12, 1, 6, 56, 0, [DateTimeKind]::Utc)
$st = @{}
$d = @()
foreach ($i in 0..3) {
    $now = $t0.AddMinutes(30 * $i)
    $rec = Update-SpawnRefusedDeferral -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $payload -NowUtc $now
    $d += ((ConvertTo-UtcInstant $rec.next_at) - $now).TotalMinutes
}
Check 'delays grow 5, 10, 15, 15 (capped)' '5,10,15,15' ($d -join ',')
Check 'attempts counted' 4 $st['p/T-a'].attempts
Check 'first_at kept across refusals' $t0.ToString('o') $st['p/T-a'].first_at
Check 'role recorded for the watchdog' 'naysayer' $st['p/T-a'].role
$last = $t0.AddMinutes(90)
Check 'inside the backoff -> waiting' $true (Test-SpawnRefusedWaiting -State $st -Key 'p/T-a' -NowUtc $last.AddMinutes(14))
Check 'past the backoff -> not waiting' $false (Test-SpawnRefusedWaiting -State $st -Key 'p/T-a' -NowUtc $last.AddMinutes(16))
Check 'unknown key -> not waiting' $false (Test-SpawnRefusedWaiting -State $st -Key 'p/T-x' -NowUtc $last)
$round = ConvertTo-SpawnRefusedState -State (($st | ConvertTo-Json -Depth 5) | ConvertFrom-Json)
Check 'state survives a JSON round trip' 4 $round['p/T-a'].attempts
# Gate round 2, objection 2: only proof of a spawn (rounds > 0 on the conductor's stop line) ends it.
Check 'episode ends on exit 0 with a dispatched round' $true (Test-SpawnRefusedEpisodeOver -ExitCode 0 -Rounds 1)
Check 'episode ends on exit 1 after a dispatched round (spawned, then failed)' $true (Test-SpawnRefusedEpisodeOver -ExitCode 1 -Rounds 2)
Check 'objection 2: exit 1 without a stop line does not end it (start state unknown)' $false (Test-SpawnRefusedEpisodeOver -ExitCode 1 -Rounds $null)
Check 'objection 2: exit 0 with rounds=0 does not end it (12-01: STALLED, nothing spawned)' $false (Test-SpawnRefusedEpisodeOver -ExitCode 0 -Rounds 0)
Check 'episode does not end on exit 15' $false (Test-SpawnRefusedEpisodeOver -ExitCode 15 -Rounds 1)
foreach ($c in $GitSyncDeferredExitCode, $RefSnapshotUnrecordedExitCode, $DirtyCloneExitCode, $PreflightDeferredExitCode, $PreflightRefusedExitCode) {
    Check "episode does not end on pre-spawn exit $c" $false (Test-SpawnRefusedEpisodeOver -ExitCode $c -Rounds 1)
}
$prune = @{ 'p/T-a' = @{}; 'p/T-gone' = @{} }
$removed = Remove-SpawnRefusedNotCandidates -State $prune -CandidateKeys @('p/T-a', 'p/T-b')
Check 'entries of threads that left the sweep are dropped' 'p/T-gone' ($removed -join ',')
Check 'entries of candidates are kept' $true ($prune.ContainsKey('p/T-a'))

# --- AST: where the pieces sit and what they do -------------------------------------------------------
$loop = $ast.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $n.Variable.Extent.Text -eq '$cand' -and $n.Body.Extent.Text -match 'Invoke-HeadSkipCommitLaunch' }, $true) |
    Select-Object -First 1
Check 'sweep candidate loop found' $true ($null -ne $loop)
$body = $loop.Body.Extent.Text
$posWait = $body.IndexOf('Test-SpawnRefusedWaiting -State $spawnRefusedState -Key $cand.key')
$posCommit = $body.IndexOf('Invoke-HeadSkipCommitLaunch')
$posInner = $body.IndexOf('& $inner')
$posReset = $body.IndexOf("`$spawnRefusedNote = ''")
$posBranch = $body.IndexOf('if ($code -eq $SpawnRefusedBeforeStartExitCode)')
$posNonZero = $body.IndexOf('if ($code -ne 0) {')
$posAppend = $body.IndexOf('if ($spawnRefusedNote) { $notificationBody += "`n$spawnRefusedNote" }')
$posSend = $body.IndexOf('-Key "__quarantine__/$($cand.key)"')
Check 'a waiting candidate is skipped before its LAUNCH commit' $true ($posWait -gt 0 -and $posWait -lt $posCommit)
Check 'note is reset per candidate, before the branch' $true ($posReset -gt $posInner -and $posReset -lt $posBranch)
Check 'exit-15 branch precedes the generic non-zero branch' $true ($posBranch -gt $posInner -and $posBranch -lt $posNonZero)
Check 'fallback quarantine notice appends the note before it is sent' $true ($posAppend -gt $posNonZero -and $posAppend -lt $posSend)

$branch = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -eq $SpawnRefusedBeforeStartExitCode' }, $true) | Select-Object -First 1
Check 'exit-15 branch found' $true ($null -ne $branch)
$bt = $branch.Clauses[0].Item2.Extent.Text
Check 'branch reverts the LAUNCH commit' $true ($bt -match 'Invoke-HeadSkipRevertLaunch -CommitOutput \$commitResult\.commit_output')
$ok = $branch.Clauses[0].Item2.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -eq '$revert.ok' }, $true) |
    Select-Object -First 1
Check 'reverted case found' $true ($null -ne $ok)
$okt = $ok.Clauses[0].Item2.Extent.Text
Check 'reverted: a deferral (continue)' $true ($okt -match '(?m)^\s*continue\s*$')
Check 'reverted: the retry is given back (retry-pending untouched)' $true ($okt -match '\$retryLaunched--')
Check 'reverted: the refusal is recorded with its backoff' $true ($okt -match 'Update-SpawnRefusedDeferral' -and $okt -match 'Save-JsonState -Path \$spawnRefusedStatePath')
Check 'reverted: no quarantine, no retry-pending write' $false ($okt -match 'Register-Candidate|New-RetryPendingRecord|New-QuarantineRecord|quarantineState')
Check 'reverted: no per-thread notice (the watchdog notifies per cause)' $false ($okt -match 'Send-NotificationIfChanged')
$after = $bt.Substring($bt.IndexOf($ok.Extent.Text) + $ok.Extent.Text.Length)
Check 'revert failed: falls through to the generic path (no continue)' $false ($after -match '(?m)^\s*continue\s*$')
Check 'revert failed: the note carries the revert error' $true ($after -match 'Get-SpawnRefusedBeforeStartNote -Output \$output -RevertError')
Check 'branch never breaks the tick' $false ($bt -match '(?m)^\s*break\s*$')
$nonZero = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -ne 0' -and $n.Clauses[0].Item2.Extent.Text -match "dispositions\[\`$cand\.key\] = 'failed'" }, $true) | Select-Object -First 1
Check 'generic branch found' $true ($null -ne $nonZero)
Check 'generic branch has no exit-15 exception' $false ($nonZero.Clauses[0].Item2.Extent.Text -match 'SpawnRefusedBeforeStart')
Check 'the episode ends only on the run''s own rounds' $true ($body -match '\$srRounds = \(Get-ConductorVerdict -Output \$output\)\.rounds' -and $body -match 'Test-SpawnRefusedEpisodeOver -ExitCode \$code -Rounds \$srRounds')

# --- driver: the 2026-12-01 incident, and the revert-failed fallback ----------------------------------
# Mirrors the pinned order: wait check -> LAUNCH commit -> exit-15 branch (revert ok: defer + continue;
# revert failed: note + generic Register-CandidateFailure).
$script:headSkip = @{}
function Invoke-Run {
    param([hashtable]$RetryState, [hashtable]$Refused, [string]$Key, [int]$Code, $Output, [datetime]$Now,
          [bool]$RevertOk = $true, $Rounds = $null)
    if (Test-SpawnRefusedWaiting -State $Refused -Key $Key -NowUtc $Now) { return @{ action = 'waiting'; note = '' } }
    if (-not $script:headSkip.ContainsKey($Key)) { $script:headSkip[$Key] = 0 }
    $script:headSkip[$Key]++                          # the LAUNCH commit made before spawn
    $spawnRefusedNote = ''
    if ($Code -eq $SpawnRefusedBeforeStartExitCode) {
        if ($RevertOk) {
            $script:headSkip[$Key]--                  # Invoke-HeadSkipRevertLaunch
            [void](Update-SpawnRefusedDeferral -State $Refused -Key $Key -Project 'p' -ThreadId 'T' -Payload (Get-SpawnRefusedPayload -Output $Output) -NowUtc $Now)
            return @{ action = 'deferred'; note = '' }
        }
        $spawnRefusedNote = Get-SpawnRefusedBeforeStartNote -Output $Output -RevertError 'revert refused'
    }
    if ($Refused.ContainsKey($Key) -and (Test-SpawnRefusedEpisodeOver -ExitCode $Code -Rounds $Rounds)) { [void]$Refused.Remove($Key) }
    if ($Code -eq 0) { return @{ action = 'ok'; note = '' } }
    $rec = New-RetryPendingRecord -FirstFailureAt ($Now.ToString('o')) -ExitCode $Code -StopReason '' `
        -ErrorCode '' -FailureClass 'unknown' -FailureHead 'm9' -FailureControl 'run' -SessionLogPath 'x.log'
    $t = Register-CandidateFailure -RetryState $RetryState -Key $Key -Record $rec -Now $Now
    return @{ action = $t.action; note = $spawnRefusedNote }
}
$key = 'spirrow-mindwire/T-duplicate-dispatch-onto-one-thread-has-no-detector'
$rs = @{ pending = @{}; events = @() }
$ref = @{}
$a1 = Invoke-Run -RetryState $rs -Refused $ref -Key $key -Code 15 -Output $out15 -Now ([datetime]::new(2026, 12, 1, 6, 56, 44, [DateTimeKind]::Utc))
$a2 = Invoke-Run -RetryState $rs -Refused $ref -Key $key -Code 15 -Output $out15 -Now ([datetime]::new(2026, 12, 1, 7, 14, 48, [DateTimeKind]::Utc))
Check 'incident: both refusals are deferrals' 'deferred/deferred' "$($a1.action)/$($a2.action)"
Check 'incident: nothing quarantined, no retry-pending' 0 $rs.pending.Count
Check 'incident: launches_same_head stays 0 through the refusals' 0 $script:headSkip[$key]
$a3 = Invoke-Run -RetryState $rs -Refused $ref -Key $key -Code 0 -Output @() -Now ([datetime]::new(2026, 12, 1, 7, 30, 0, [DateTimeKind]::Utc)) -Rounds 1
Check 'incident: the next launch is the FIRST on this head (was 3 -> STALLED on 12-01)' 1 $script:headSkip[$key]
Check 'incident: a launch that dispatched a round ends the episode' $false ($ref.ContainsKey($key))
Check 'incident: that launch ran' 'ok' $a3.action
$keep = @{}
$k1 = Invoke-Run -RetryState @{ pending = @{}; events = @() } -Refused $keep -Key 'p/T-k' -Code 15 -Output $out15 -Now $t0
$k2 = Invoke-Run -RetryState @{ pending = @{}; events = @() } -Refused $keep -Key 'p/T-k' -Code 0 -Output @() -Now $t0.AddMinutes(20) -Rounds 0
Check 'objection 2: a stand-down that spawned nothing keeps the episode' $true ($keep.ContainsKey('p/T-k'))
$k3 = Invoke-Run -RetryState @{ pending = @{}; events = @() } -Refused $keep -Key 'p/T-k' -Code 1 -Output @() -Now $t0.AddMinutes(40)
Check 'objection 2: an exit 1 with no stop line keeps the episode' $true ($keep.ContainsKey('p/T-k'))
$w = Invoke-Run -RetryState @{ pending = @{}; events = @() } -Refused @{ 'p/T-w' = @{ next_at = '2026-12-01T08:00:00.0000000Z'; attempts = 1 } } `
    -Key 'p/T-w' -Code 0 -Output @() -Now ([datetime]::new(2026, 12, 1, 7, 55, 0, [DateTimeKind]::Utc))
Check 'a candidate inside its backoff is not launched' 'waiting' $w.action

$script:headSkip = @{}
$rsF = @{ pending = @{}; events = @() }
$f1 = Invoke-Run -RetryState $rsF -Refused @{} -Key 'p/T-f' -Code 15 -Output $out15 -Now $t0 -RevertOk $false
$f2 = Invoke-Run -RetryState $rsF -Refused @{} -Key 'p/T-f' -Code 15 -Output $out15 -Now $t0.AddMinutes(10) -RevertOk $false
Check 'revert failed: retry then quarantine, as before' 'retry-scheduled/quarantine' "$($f1.action)/$($f2.action)"
Check 'revert failed: counted' 2 $script:headSkip['p/T-f']
Check 'revert failed: the quarantine notice says it was counted' $true ($f2.note -like '*数えられています*')

$script:headSkip = @{}
$rs8 = @{ pending = @{}; events = @() }
$u1 = Invoke-Run -RetryState $rs8 -Refused @{} -Key 'p/T-u' -Code 99 -Output @() -Now $t0
$u2 = Invoke-Run -RetryState $rs8 -Refused @{} -Key 'p/T-u' -Code 99 -Output @() -Now $t0.AddMinutes(10)
Check '8. unknown code: retry then quarantine, as before' 'retry-scheduled/quarantine' "$($u1.action)/$($u2.action)"
Check '8. unknown code: launches_same_head counted twice' 2 $script:headSkip['p/T-u']
Check '8. unknown code: no not-started line' '' $u2.note

if ($script:failures -gt 0) { Write-Host "$($script:failures) check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
exit 0
