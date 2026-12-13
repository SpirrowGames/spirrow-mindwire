# Regression guard for the sweep's naysayer-hold handling (deploy/run-conductor-scheduled.ps1).
#
# T-transient-naysayer-502-should-not-quarantine, design v2.1 (Bohr msg-11759, D-2 replaced by
# msg-11761; go Einstein msg-11762). When mindwire-loop exits $NaysayerBackendHeldExitCode (the run
# ended on a transient Lexora hold — quota_hold / failure_hold — raised before anything was posted)
# the wrapper must:
#   * D-3a: revert the LAUNCH (not counted toward launches_same_head), leave retry-pending alone, NOT
#     quarantine, and sit above the generic non-zero branch; if the revert fails, take the generic path;
#   * D-3b: keep one episode per candidate in state\naysayer-hold.json whose first_at and deadline carry
#     over across reasons; end it on exit 0 / 2, on quarantine, or on Clear-Quarantine — and on nothing
#     else (exit 1 / 11 / 13 / 15 leave it);
#   * D-4 / Obj-1-1: give the episode up — quarantine with failure_class=lexora_<last reason> and
#     consecutive_failures=attempts — once its persisted deadline (first_at + 6h) is reached or it has
#     made 30 attempts, judged when the sweep decides whether to launch; next_at is
#     min(max(now + 15 min, hold_until), deadline);
#   * D-4: send one host-wide notice (key naysayer-hold, signature = the oldest first_at) once that
#     oldest episode is an hour old.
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
                  'ConvertTo-NaysayerHoldState', 'Update-NaysayerHoldEpisode', 'Test-NaysayerHoldExhausted',
                  'Test-NaysayerHoldWaiting', 'Test-NaysayerHoldEpisodeOver', 'New-NaysayerHoldQuarantineRecord',
                  'Get-NaysayerHoldNotice', 'Get-LaunchDeferredCause') {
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
$NaysayerHoldRetryInterval = Invoke-Expression (Get-ScriptValue '$NaysayerHoldRetryInterval')
$NaysayerHoldWindow = Invoke-Expression (Get-ScriptValue '$NaysayerHoldWindow')
$NaysayerHoldMaxAttempts = [int](Get-ScriptValue '$NaysayerHoldMaxAttempts')
$NaysayerHoldNotifyAfter = Invoke-Expression (Get-ScriptValue '$NaysayerHoldNotifyAfter')
Check 'D-3d: retry every 15 min' 15 $NaysayerHoldRetryInterval.TotalMinutes
Check 'D-4: deadline is first_at + 6h' 6 $NaysayerHoldWindow.TotalHours
Check 'D-4: at most 30 attempts' 30 $NaysayerHoldMaxAttempts
Check 'D-4: host-wide notice after 1h' 1 $NaysayerHoldNotifyAfter.TotalHours
Check 'state file is state\naysayer-hold.json' $true ((Get-ScriptValue '$naysayerHoldStatePath') -match 'state\\naysayer-hold\.json')

# --- payload ------------------------------------------------------------------------------------------
$out16 = @('noise', 'MINDWIRE_LEXORA_FAILURE {"hold_until": null, "lexora_reason": "quota_hold", "status": 502}',
           'MINDWIRE_NAYSAYER_HELD_PAYLOAD {"detail": "held", "hold_until": null, "lexora_reason": "quota_hold", "role": "naysayer"}')
$p = Get-NaysayerHeldPayload -Output $out16
Check 'payload: reason read verbatim' 'quota_hold' $p.lexora_reason
Check 'payload: role read' 'naysayer' $p.role
Check 'payload: no hold_until' '' $p.hold_until
$pMissing = Get-NaysayerHeldPayload -Output @('nothing here')
Check 'payload: a missing row reads as unknown' 'unknown' $pMissing.lexora_reason
$pBroken = Get-NaysayerHeldPayload -Output @('MINDWIRE_NAYSAYER_HELD_PAYLOAD {not json')
Check 'payload: a broken row reads as unknown' 'unknown' $pBroken.lexora_reason

# --- episode: carry-over, next_at, deadline -----------------------------------------------------------
$t0 = [datetime]::new(2026, 12, 9, 7, 0, 0, [DateTimeKind]::Utc)
$st = @{}
$r1 = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $p -NowUtc $t0
Check 'first attempt counts 1' 1 $r1.attempts
Check 'deadline = first_at + 6h' ($t0.AddHours(6).ToString('o')) $r1.deadline
Check 'next_at = now + 15 min' ($t0.AddMinutes(15).ToString('o')) $r1.next_at
$pFh = @{ role = 'naysayer'; lexora_reason = 'failure_hold'; hold_until = ''; detail = '' }
$r2 = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $pFh -NowUtc $t0.AddMinutes(20)
Check 'Obj-1-2: a reason change keeps first_at' ($t0.ToString('o')) $r2.first_at
Check 'Obj-1-2: a reason change keeps the deadline' ($t0.AddHours(6).ToString('o')) $r2.deadline
Check 'Obj-1-2: a reason change keeps counting' 2 $r2.attempts
Check 'last_reason follows the latest attempt' 'failure_hold' $r2.last_reason
$pHu = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = $t0.AddHours(1).ToString('o'); detail = '' }
$r3 = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $pHu -NowUtc $t0.AddMinutes(40)
Check 'a later hold_until is waited for' ($t0.AddHours(1).ToString('o')) $r3.next_at
$pFar = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = $t0.AddHours(12).ToString('o'); detail = '' }
$r4 = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $pFar -NowUtc $t0.AddHours(2)
Check 'Obj-1-1: next_at never passes the deadline' ($t0.AddHours(6).ToString('o')) $r4.next_at
$pEarly = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = $t0.ToString('o'); detail = '' }
$r5 = Update-NaysayerHoldEpisode -State $st -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' -Payload $pEarly -NowUtc $t0.AddHours(3)
Check 'an earlier hold_until does not shorten the interval' ($t0.AddHours(3).AddMinutes(15).ToString('o')) $r5.next_at
$rLate = Update-NaysayerHoldEpisode -State @{ 'p/T-l' = @{ first_at = $t0.ToString('o'); deadline = $t0.AddHours(6).ToString('o'); attempts = 3 } } `
    -Key 'p/T-l' -Project 'p' -ThreadId 'T-l' -Payload $p -NowUtc $t0.AddHours(5).AddMinutes(55)
Check 'Obj-1-1: next_at is clipped to the deadline near its end' ($t0.AddHours(6).ToString('o')) $rLate.next_at

# --- round-trip through JSON (what Save-JsonState / Get-JsonState do) ---------------------------------
$json = $st | ConvertTo-Json -Depth 5
$back = ConvertTo-NaysayerHoldState -State ($json | ConvertFrom-Json)
Check 'state round-trips: attempts' 5 $back['p/T-a'].attempts
Check 'state round-trips: deadline' ($t0.AddHours(6).ToString('o')) $back['p/T-a'].deadline
Check 'state round-trips: last_reason' 'quota_hold' $back['p/T-a'].last_reason

# --- waiting / exhausted ------------------------------------------------------------------------------
Check 'waiting before next_at' $true (Test-NaysayerHoldWaiting -State $st -Key 'p/T-a' -NowUtc $t0.AddHours(3).AddMinutes(5))
Check 'not waiting at next_at' $false (Test-NaysayerHoldWaiting -State $st -Key 'p/T-a' -NowUtc $t0.AddHours(3).AddMinutes(15))
Check 'no episode: not waiting' $false (Test-NaysayerHoldWaiting -State $st -Key 'p/T-none' -NowUtc $t0)
Check 'no episode: not exhausted' $false (Test-NaysayerHoldExhausted -State $st -Key 'p/T-none' -NowUtc $t0)
Check 'before the deadline: not exhausted' $false (Test-NaysayerHoldExhausted -State $st -Key 'p/T-a' -NowUtc $t0.AddHours(5).AddMinutes(59))
Check 'Obj-1-1: AT the deadline: exhausted' $true (Test-NaysayerHoldExhausted -State $st -Key 'p/T-a' -NowUtc $t0.AddHours(6))
Check 'Obj-1-1: a WAITING candidate past its deadline is exhausted (no Lexora call needed)' $true `
    (Test-NaysayerHoldExhausted -State @{ 'k' = @{ attempts = 1; deadline = $t0.ToString('o'); next_at = $t0.AddHours(1).ToString('o') } } -Key 'k' -NowUtc $t0.AddMinutes(1))
Check '29 attempts: not exhausted' $false (Test-NaysayerHoldExhausted -State @{ 'k' = @{ attempts = 29; deadline = $t0.AddHours(6).ToString('o') } } -Key 'k' -NowUtc $t0)
Check '30 attempts: exhausted' $true (Test-NaysayerHoldExhausted -State @{ 'k' = @{ attempts = 30; deadline = $t0.AddHours(6).ToString('o') } } -Key 'k' -NowUtc $t0)
Check 'fail-closed: an unreadable deadline is exhausted' $true (Test-NaysayerHoldExhausted -State @{ 'k' = @{ attempts = 1; deadline = '' } } -Key 'k' -NowUtc $t0)

# --- episode end (D-3b) -------------------------------------------------------------------------------
Check 'exit 0 ends the episode' $true (Test-NaysayerHoldEpisodeOver -ExitCode 0)
Check 'exit 2 ends the episode' $true (Test-NaysayerHoldEpisodeOver -ExitCode 2)
foreach ($c in 1, 11, 13, 15, 16) {
    Check "exit $c leaves the episode" $false (Test-NaysayerHoldEpisodeOver -ExitCode $c)
}

# --- give-up record (D-4) -----------------------------------------------------------------------------
$q = New-NaysayerHoldQuarantineRecord -Episode $back['p/T-a'] -NowUtc $t0.AddHours(6) -FailureHead 'msg-1' -FailureControl 'run'
Check 'D-4: failure_class = lexora_<last reason>' 'lexora_quota_hold' $q.failure_class
Check 'D-4: consecutive_failures = attempts' 5 $q.consecutive_failures
Check 'D-4: exit code 16' 16 $q.exit_code
Check 'D-4: first failure = episode first_at' ($t0.ToString('o')) $q.first_failure_at
Check 'requirement 3: stop_reason names the Lexora reason, not unknown' 'naysayer_backend_held:quota_hold' $q.stop_reason

# --- host-wide notice (D-4) ---------------------------------------------------------------------------
Check 'no notice for an empty state' $null (Get-NaysayerHoldNotice -State @{} -NowUtc $t0)
$ns = @{ 'p/T-a' = @{ first_at = $t0.ToString('o'); last_reason = 'quota_hold'; attempts = 3 }
         'q/T-b' = @{ first_at = $t0.AddMinutes(30).ToString('o'); last_reason = 'failure_hold'; attempts = 1 } }
Check 'no notice before the oldest episode is 1h old' $null (Get-NaysayerHoldNotice -State $ns -NowUtc $t0.AddMinutes(59))
$n = Get-NaysayerHoldNotice -State $ns -NowUtc $t0.AddHours(1)
Check 'notice at 1h: one host-wide key' 'naysayer-hold' $n.key
Check 'notice signature = oldest first_at' ($t0.ToString('o')) $n.signature
Check 'notice lists every waiting thread with its reason' $true ($n.message -match 'p/T-a reason=quota_hold' -and $n.message -match 'q/T-b reason=failure_hold')

Check 'held dispositions keep the launch-deferred row' $true ($null -eq (Get-LaunchDeferredCause -Disposition 'naysayer-held') -and
                                                            $null -eq (Get-LaunchDeferredCause -Disposition 'naysayer-held-wait'))

# --- AST: where the pieces sit and what they do -------------------------------------------------------
$loop = $ast.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $n.Variable.Extent.Text -eq '$cand' -and $n.Body.Extent.Text -match 'Invoke-HeadSkipCommitLaunch' }, $true) |
    Select-Object -First 1
Check 'sweep candidate loop found' $true ($null -ne $loop)
$body = $loop.Body.Extent.Text
$posQuar = $body.IndexOf('if ($quarantineState.ContainsKey($cand.key)) {')
$posExh = $body.IndexOf('Test-NaysayerHoldExhausted -State $naysayerHoldState -Key $cand.key -NowUtc $nowUtc')
$posWait = $body.IndexOf('Test-NaysayerHoldWaiting -State $naysayerHoldState -Key $cand.key -NowUtc $nowUtc')
$posCommit = $body.IndexOf('Invoke-HeadSkipCommitLaunch')
$posInner = $body.IndexOf('& $inner')
$posReset = $body.IndexOf("`$naysayerHeldNote = ''")
$posBranch = $body.IndexOf('if ($code -eq $NaysayerBackendHeldExitCode)')
$posNonZero = $body.IndexOf('if ($code -ne 0) {')
Check 'Obj-1-1: give-up is judged before the LAUNCH commit, after the quarantine skip' $true ($posExh -gt $posQuar -and $posExh -lt $posCommit)
Check 'a waiting candidate is skipped before its LAUNCH commit, after the give-up check' $true ($posWait -gt $posExh -and $posWait -lt $posCommit)
Check 'note is reset per candidate, before the branch' $true ($posReset -gt $posInner -and $posReset -lt $posBranch)
Check 'D-3a: exit-16 branch precedes the generic non-zero branch' $true ($posBranch -gt $posInner -and $posBranch -lt $posNonZero)

$exh = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -match '^Test-NaysayerHoldExhausted' }, $true) | Select-Object -First 1
$et = $exh.Clauses[0].Item2.Extent.Text
Check 'give-up quarantines with the episode record' $true ($et -match 'New-NaysayerHoldQuarantineRecord' -and $et -match '\$quarantineState\[\$cand\.key\] = \$rec')
Check 'give-up ends the episode and saves it' $true ($et -match '\$naysayerHoldState\.Remove\(\$cand\.key\)' -and $et -match 'Save-JsonState -Path \$naysayerHoldStatePath')
Check 'give-up notifies (Discord)' $true ($et -match 'Send-StopNotificationIfChanged')
Check 'give-up does not launch (continue)' $true ($et -match '(?m)^\s*continue\s*$')

$branch = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -eq $NaysayerBackendHeldExitCode' }, $true) | Select-Object -First 1
Check 'exit-16 branch found' $true ($null -ne $branch)
$bt = $branch.Clauses[0].Item2.Extent.Text
Check 'D-3a: branch reverts the LAUNCH commit' $true ($bt -match 'Invoke-HeadSkipRevertLaunch -CommitOutput \$commitResult\.commit_output')
$ok = $branch.Clauses[0].Item2.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -eq '$revert.ok' }, $true) |
    Select-Object -First 1
$okt = $ok.Clauses[0].Item2.Extent.Text
Check 'reverted: a deferral (continue)' $true ($okt -match '(?m)^\s*continue\s*$')
Check 'reverted: retry-pending untouched (the retry is given back)' $true ($okt -match '\$retryLaunched--')
Check 'reverted: the attempt is recorded and saved' $true ($okt -match 'Update-NaysayerHoldEpisode' -and $okt -match 'Save-JsonState -Path \$naysayerHoldStatePath')
Check 'reverted: no quarantine, no retry-pending write' $false ($okt -match 'Register-Candidate|New-RetryPendingRecord|New-QuarantineRecord|quarantineState')
Check 'reverted: no per-thread notice' $false ($okt -match 'Send-NotificationIfChanged|Send-StopNotificationIfChanged')
$after = $bt.Substring($bt.IndexOf($ok.Extent.Text) + $ok.Extent.Text.Length)
Check 'revert failed: falls through to the generic path (no continue)' $false ($after -match '(?m)^\s*continue\s*$')
Check 'revert failed: the episode is left alone' $false ($after -match 'naysayerHoldState')
Check 'branch never breaks the tick' $false ($bt -match '(?m)^\s*break\s*$')

$nonZero = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -ne 0' -and $n.Clauses[0].Item2.Extent.Text -match "dispositions\[\`$cand\.key\] = 'failed'" }, $true) | Select-Object -First 1
Check 'generic branch has no exit-16 exception' $false ($nonZero.Clauses[0].Item2.Extent.Text -match 'NaysayerBackendHeld')
Check 'D-3b: a generic quarantine ends the episode' $true ($body -match "(?s)retry-failed→quarantined.*?\`$naysayerHoldState\.Remove\(\`$cand\.key\)" -or
                                                         ($body.IndexOf('episode over (quarantined, exit=$code)') -gt $posNonZero))
Check 'D-3b: exit 0 / 2 end the episode in the loop' $true ($body -match 'Test-NaysayerHoldEpisodeOver -ExitCode \$code')

# --- Clear-Quarantine ends the episode (D-3b) ---------------------------------------------------------
$tmp = Join-Path $repoRoot ".git/mindwire-scratch/test-naysayer-held-$PID"
New-Item -ItemType Directory -Force -Path (Join-Path $tmp 'state') | Out-Null
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText((Join-Path $tmp 'state/quarantine.json'),
        '{"p/T-a": {"state": "quarantined", "exit_code": 16}}', $utf8)
    [System.IO.File]::WriteAllText((Join-Path $tmp 'state/naysayer-hold.json'),
        '{"p/T-a": {"attempts": 3}, "q/T-b": {"attempts": 1}}', $utf8)
    & pwsh -NoProfile -File (Join-Path $repoRoot 'deploy/Clear-Quarantine.ps1') -Thread 'p/T-a' -Reason 'test' -DataDir $tmp -Confirm:$false | Out-Null
    $left = Get-Content -Raw (Join-Path $tmp 'state/naysayer-hold.json') | ConvertFrom-Json
    Check 'Clear-Quarantine drops the cleared thread''s episode' $false ($left.PSObject.Properties.Name -contains 'p/T-a')
    Check 'Clear-Quarantine keeps other episodes' $true ($left.PSObject.Properties.Name -contains 'q/T-b')
}
finally { Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue }

if ($script:failures -gt 0) { Write-Host "$($script:failures) check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
exit 0
