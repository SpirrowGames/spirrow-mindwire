# Regression guard for the sweep's naysayer-backend-held handling (deploy/run-conductor-scheduled.ps1).
#
# T-transient-naysayer-502-should-not-quarantine, design v2.1 (Bohr msg-11759 / msg-11761, go Einstein
# msg-11762). When mindwire-loop exits $NaysayerBackendHeldExitCode (the naysayer's Lexora backend
# answered a transient hold before anything was posted) the wrapper must:
#   * D-3a: revert the LAUNCH (never counted toward launches_same_head), leave retry-pending alone, NOT
#     quarantine; only a failed revert keeps the generic exit-1 path;
#   * D-3b: keep ONE episode per thread whatever the reason, ended only by exit 0 / 2, by a quarantine
#     and by Clear-Quarantine;
#   * D-4 / Obj-1-1: next_at = min(max(backoff, hold_until), deadline), deadline = first_at + 6 h; the
#     cap (deadline or 30 holds) is judged before every launch, and reaching it quarantines with
#     failure_class lexora_<reason> without calling Lexora; one host-wide notice after an hour.
# Functions are lifted out of the sweep script's AST (dot-sourcing would run the sweep); the inline loop
# is pinned structurally on the AST.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw "deploy/run-conductor-scheduled.ps1 does not parse" }

function Write-Log { param([string]$Message) }

$functions = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in 'ConvertTo-RetryIso', 'ConvertTo-UtcInstant', 'New-QuarantineRecord', 'Get-NaysayerHeldPayload',
                  'ConvertTo-NaysayerHoldState', 'Update-NaysayerHoldEpisode', 'Get-NaysayerHoldDecision',
                  'Test-NaysayerHoldEpisodeOver', 'New-NaysayerHoldQuarantineRecord', 'Get-NaysayerHoldNotice',
                  'Get-LaunchDeferredCause') {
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
$NaysayerBackendHeldExitCode = [int](Get-ScriptValue '$NaysayerBackendHeldExitCode')
Check 'NaysayerBackendHeldExitCode is 16 (1-15 taken)' 16 $NaysayerBackendHeldExitCode
$NaysayerHoldMaxDuration = Invoke-Expression (Get-ScriptValue '$NaysayerHoldMaxDuration')
$NaysayerHoldMaxAttempts = [int](Get-ScriptValue '$NaysayerHoldMaxAttempts')
$NaysayerHoldNoticeAfter = Invoke-Expression (Get-ScriptValue '$NaysayerHoldNoticeAfter')
$SpawnRefusedRetryBase = Invoke-Expression (Get-ScriptValue '$SpawnRefusedRetryBase')
$SpawnRefusedRetryCap = Invoke-Expression (Get-ScriptValue '$SpawnRefusedRetryCap')
Check 'D-4: cap is 6 h' 6 $NaysayerHoldMaxDuration.TotalHours
Check 'D-4: cap is 30 holds' 30 $NaysayerHoldMaxAttempts
Check 'D-4: notice after 1 h' 1 $NaysayerHoldNoticeAfter.TotalHours

# --- payload ------------------------------------------------------------------------------------------
function New-Out { param([string]$Reason, [string]$HoldUntil = $null)
    $row = [ordered]@{ detail = 'held'; hold_until = $HoldUntil; lexora_reason = $Reason; role = 'naysayer' } | ConvertTo-Json -Compress
    return @('Traceback (most recent call last):', "MINDWIRE_LEXORA_FAILURE {}", "MINDWIRE_NAYSAYER_HELD_PAYLOAD $row")
}
$pq = Get-NaysayerHeldPayload -Output (New-Out 'quota_hold')
Check 'payload reason' 'quota_hold' $pq.lexora_reason
Check 'payload role' 'naysayer' $pq.role
Check 'unreadable payload -> reason unknown' 'unknown' (Get-NaysayerHeldPayload -Output @('MINDWIRE_NAYSAYER_HELD_PAYLOAD {bad')).lexora_reason
Check 'missing payload -> reason unknown' 'unknown' (Get-NaysayerHeldPayload -Output @()).lexora_reason

# --- episode: backoff, deadline, reason switch (Obj-1-1 / Obj-1-2) ------------------------------------
$t0 = [datetime]::new(2026, 12, 9, 7, 47, 0, [DateTimeKind]::Utc)
$st = @{}
$d = @()
foreach ($i in 0..3) {
    $now = $t0.AddMinutes(30 * $i)
    $reason = if ($i -lt 2) { 'quota_hold' } else { 'failure_hold' }
    $rec = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload (Get-NaysayerHeldPayload -Output (New-Out $reason)) -NowUtc $now
    $d += ((ConvertTo-UtcInstant $rec.next_at) - $now).TotalMinutes
}
Check 'backoff 5, 10, 15, 15 (the exit-15 schedule)' '5,10,15,15' ($d -join ',')
Check 'Obj-1-2: reason switch keeps attempts' 4 $st['p/T-a'].attempts
Check 'Obj-1-2: reason switch keeps first_at' $t0.ToString('o') $st['p/T-a'].first_at
Check 'Obj-1-2: reason switch keeps the deadline (first_at + 6 h)' $t0.AddHours(6).ToString('o') $st['p/T-a'].deadline
Check 'last reason recorded' 'failure_hold' $st['p/T-a'].last_reason
$round = ConvertTo-NaysayerHoldState -State (($st | ConvertTo-Json -Depth 5) | ConvertFrom-Json)
Check 'state survives a JSON round trip (attempts)' 4 $round['p/T-a'].attempts
Check 'state survives a JSON round trip (deadline)' $t0.AddHours(6).ToString('o') $round['p/T-a'].deadline

# hold_until later than the backoff is waited for, but never past the deadline (Obj-1-1).
$sh = @{}
$r1 = Update-NaysayerHoldEpisode -State $sh -Key 'p/T-h' -Project 'p' -ThreadId 'T-h' -Payload (Get-NaysayerHeldPayload -Output (New-Out 'quota_hold' $t0.AddHours(2).ToString('o'))) -NowUtc $t0
Check 'hold_until later than the backoff is the next attempt' $t0.AddHours(2).ToString('o') $r1.next_at
$r2 = Update-NaysayerHoldEpisode -State $sh -Key 'p/T-h' -Project 'p' -ThreadId 'T-h' -Payload (Get-NaysayerHeldPayload -Output (New-Out 'quota_hold' $t0.AddDays(1).ToString('o'))) -NowUtc $t0.AddHours(2)
Check 'Obj-1-1: a next-day hold_until is cut to the deadline' $t0.AddHours(6).ToString('o') $r2.next_at

# --- the decision before a launch ---------------------------------------------------------------------
Check 'no episode -> none' 'none' (Get-NaysayerHoldDecision -State $st -Key 'p/T-x' -NowUtc $t0)
$last = $t0.AddMinutes(90)
Check 'inside the backoff -> wait' 'wait' (Get-NaysayerHoldDecision -State $st -Key 'p/T-a' -NowUtc $last.AddMinutes(14))
Check 'past the backoff -> retry' 'retry' (Get-NaysayerHoldDecision -State $st -Key 'p/T-a' -NowUtc $last.AddMinutes(16))
Check 'Obj-1-1: deadline reached while waiting -> capped' 'capped' (Get-NaysayerHoldDecision -State $sh -Key 'p/T-h' -NowUtc $t0.AddHours(6))
Check 'just before the deadline, still waiting' 'wait' (Get-NaysayerHoldDecision -State $sh -Key 'p/T-h' -NowUtc $t0.AddHours(6).AddSeconds(-1))
$sc = @{}
foreach ($i in 1..29) { [void](Update-NaysayerHoldEpisode -State $sc -Key 'p/T-c' -Project 'p' -ThreadId 'T-c' -Payload $pq -NowUtc $t0.AddMinutes($i)) }
Check '29 holds -> not capped' $true ((Get-NaysayerHoldDecision -State $sc -Key 'p/T-c' -NowUtc $t0.AddMinutes(30)) -ne 'capped')
[void](Update-NaysayerHoldEpisode -State $sc -Key 'p/T-c' -Project 'p' -ThreadId 'T-c' -Payload $pq -NowUtc $t0.AddMinutes(30))
Check '30 holds -> capped' 'capped' (Get-NaysayerHoldDecision -State $sc -Key 'p/T-c' -NowUtc $t0.AddMinutes(30))
$bad = @{ 'p/T-b' = @{ deadline = 'garbage'; next_at = $null; attempts = 1 } }
Check 'unreadable deadline -> capped (fail-closed, never an unbounded wait)' 'capped' (Get-NaysayerHoldDecision -State $bad -Key 'p/T-b' -NowUtc $t0)

# --- episode end (D-3b) -------------------------------------------------------------------------------
Check 'D-3b: exit 0 ends the episode' $true (Test-NaysayerHoldEpisodeOver -ExitCode 0)
Check 'D-3b: exit 2 ends the episode' $true (Test-NaysayerHoldEpisodeOver -ExitCode 2)
foreach ($c in 1, 9, 11, 12, 13, 15, 16) {
    Check "D-3b: exit $c does not end the episode" $false (Test-NaysayerHoldEpisodeOver -ExitCode $c)
}

# --- the cap's quarantine record (D-4, requirement 3) -------------------------------------------------
$q = New-NaysayerHoldQuarantineRecord -Episode $st['p/T-a'] -NowIso $t0.AddHours(6).ToString('o') -FailureHead 'm1' -FailureControl 'run' -SessionLogPath 'x.log'
Check 'D-4: failure_class is lexora_<last reason>' 'lexora_failure_hold' $q.failure_class
Check 'D-4: consecutive_failures is the attempts' 4 $q.consecutive_failures
Check 'requirement 3: stop_reason names the hold and its reason, not unknown' 'naysayer_backend_held:failure_hold' $q.stop_reason
Check 'D-4: first_failure_at is the episode start' $t0.ToString('o') $q.first_failure_at
Check 'exit_code is 16' 16 $q.exit_code

# --- the host-wide notice (D-4) -----------------------------------------------------------------------
Check 'no notice before an hour' $null (Get-NaysayerHoldNotice -State $st -NowUtc $t0.AddMinutes(59))
$n = Get-NaysayerHoldNotice -State $st -NowUtc $t0.AddMinutes(60)
Check 'notice after an hour: one host-wide key' 'naysayer-hold' $n.key
Check 'notice signature is the earliest first_at' $t0.ToString('o') $n.signature
Check 'notice lists the waiting thread and reason' $true ($n.message -like '*p/T-a (reason=failure_hold*')
Check 'no episodes -> no notice' $null (Get-NaysayerHoldNotice -State @{} -NowUtc $t0)

# --- launch-deferred rows are kept, not cleared, by a hold ------------------------------------------
$sweepOwnerMap = @{}; $controlByProject = @{}
Check 'naysayer-held keeps the launch-deferred row' $null (Get-LaunchDeferredCause -Disposition 'naysayer-held')
Check 'naysayer-hold-wait keeps the launch-deferred row' $null (Get-LaunchDeferredCause -Disposition 'naysayer-hold-wait')

# --- AST: where the pieces sit and what they do -------------------------------------------------------
$loop = $ast.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $n.Variable.Extent.Text -eq '$cand' -and $n.Body.Extent.Text -match 'Invoke-HeadSkipCommitLaunch' }, $true) |
    Select-Object -First 1
Check 'sweep candidate loop found' $true ($null -ne $loop)
$body = $loop.Body.Extent.Text
$posDecide = $body.IndexOf('Get-NaysayerHoldDecision -State $naysayerHoldState -Key $cand.key -NowUtc $nowUtc')
$posCommit = $body.IndexOf('Invoke-HeadSkipCommitLaunch')
$posInner = $body.IndexOf('& $inner')
$posBranch = $body.IndexOf('if ($code -eq $NaysayerBackendHeldExitCode)')
$posNonZero = $body.IndexOf('if ($code -ne 0) {')
Check 'Obj-1-1: the cap is judged before the LAUNCH commit' $true ($posDecide -gt 0 -and $posDecide -lt $posCommit)
Check 'D-3a: exit-16 branch precedes the generic non-zero branch' $true ($posBranch -gt $posInner -and $posBranch -lt $posNonZero)

$pre = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq "`$nhDecision -eq 'capped'" }, $true) | Select-Object -First 1
Check 'pre-launch cap branch found' $true ($null -ne $pre)
$pt = $pre.Clauses[0].Item2.Extent.Text
Check 'pre-launch cap: quarantines' $true ($pt -match 'quarantineState\[\$cand\.key\] = New-NaysayerHoldQuarantineRecord')
Check 'pre-launch cap: ends the episode' $true ($pt -match '\$naysayerHoldState\.Remove\(\$cand\.key\)')
Check 'pre-launch cap: no launch (continue)' $true ($pt -match '(?m)^\s*continue\s*$')
Check 'pre-launch cap: Lexora not called (no launch, no commit)' $false ($pt -match 'Invoke-HeadSkipCommitLaunch|& \$inner')
$wait = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq "`$nhDecision -eq 'wait'" }, $true) | Select-Object -First 1
Check 'wait branch skips the candidate' $true ($null -ne $wait -and $wait.Clauses[0].Item2.Extent.Text -match '(?m)^\s*continue\s*$')

$branch = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -eq $NaysayerBackendHeldExitCode' }, $true) | Select-Object -First 1
Check 'exit-16 branch found' $true ($null -ne $branch)
$bt = $branch.Clauses[0].Item2.Extent.Text
Check 'D-3a: branch reverts the LAUNCH commit' $true ($bt -match 'Invoke-HeadSkipRevertLaunch -CommitOutput \$commitResult\.commit_output')
$ok = $branch.Clauses[0].Item2.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -eq '$revert.ok' }, $true) |
    Select-Object -First 1
Check 'reverted case found' $true ($null -ne $ok)
$okt = $ok.Clauses[0].Item2.Extent.Text
Check 'reverted: the retry is given back (retry-pending untouched)' $true ($okt -match '\$retryLaunched--')
Check 'reverted: the hold is recorded in the episode file' $true ($okt -match 'Update-NaysayerHoldEpisode' -and $okt -match 'Save-JsonState -Path \$naysayerHoldStatePath')
Check 'reverted: no retry-pending write' $false ($okt -match 'Register-Candidate|New-RetryPendingRecord')
Check 'reverted: the cap is judged right after the hold' $true ($okt -match "Get-NaysayerHoldDecision[^\n]*-eq 'capped'")
$capIf = $ok.Clauses[0].Item2.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -match 'capped' }, $true) | Select-Object -First 1
$beforeCap = $okt.Substring(0, $okt.IndexOf($capIf.Extent.Text))
$afterCap = $okt.Substring($okt.IndexOf($capIf.Extent.Text) + $capIf.Extent.Text.Length)
Check 'below the cap: no quarantine' $false (($beforeCap + $afterCap) -match 'quarantineState|New-QuarantineRecord|New-NaysayerHoldQuarantineRecord')
Check 'below the cap: a deferral (continue)' $true ($afterCap -match '(?m)^\s*continue\s*$')
Check 'at the cap: quarantine with the hold record and end the episode' $true ($capIf.Extent.Text -match 'New-NaysayerHoldQuarantineRecord' -and $capIf.Extent.Text -match '\$naysayerHoldState\.Remove')
$after = $bt.Substring($bt.IndexOf($ok.Extent.Text) + $ok.Extent.Text.Length)
Check 'revert failed: falls through to the generic path (no continue)' $false ($after -match '(?m)^\s*continue\s*$')
Check 'branch never breaks the tick' $false ($bt -match '(?m)^\s*break\s*$')

Check 'D-3b: exit 0 / 2 end the episode after the run' $true ($body -match 'Test-NaysayerHoldEpisodeOver -ExitCode \$code')
$nonZero = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -ne 0' -and $n.Clauses[0].Item2.Extent.Text -match "dispositions\[\`$cand\.key\] = 'failed'" }, $true) | Select-Object -First 1
Check 'generic branch found' $true ($null -ne $nonZero)
$quarIf = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Extent.Text -match '\$quarantineState\[\$cand\.key\] = \$rec' }, $true) | Select-Object -Last 1
Check 'D-3b: the generic quarantine ends the episode too' $true ($null -ne $quarIf -and $quarIf.Extent.Text -match '\$naysayerHoldState\.Remove\(\$cand\.key\)')

# --- Clear-Quarantine ends the episode (D-3b) ---------------------------------------------------------
$clearScript = Join-Path $repoRoot "deploy/Clear-Quarantine.ps1"
$dataDir = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-nhold-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path (Join-Path $dataDir "state") -Force | Out-Null
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText((Join-Path $dataDir "state\quarantine.json"),
        (@{ 'p/T-a' = @{ state = 'quarantined' } } | ConvertTo-Json -Depth 5), $utf8)
    [System.IO.File]::WriteAllText((Join-Path $dataDir "state\naysayer-hold.json"),
        (@{ 'p/T-a' = @{ attempts = 3 }; 'p/T-other' = @{ attempts = 1 } } | ConvertTo-Json -Depth 5), $utf8)
    $null = & pwsh -NoProfile -File $clearScript -Thread 'p/T-a' -Reason 'Lexora back' -DataDir $dataDir -Confirm:$false 2>&1
    $left = Get-Content -LiteralPath (Join-Path $dataDir "state\naysayer-hold.json") -Raw | ConvertFrom-Json
    Check 'Clear-Quarantine drops the cleared thread''s episode' $false ($left.PSObject.Properties.Name -contains 'p/T-a')
    Check 'Clear-Quarantine keeps other episodes' $true ($left.PSObject.Properties.Name -contains 'p/T-other')
} finally {
    Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
}

if ($script:failures -gt 0) { Write-Host "$($script:failures) check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
exit 0
