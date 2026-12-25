# Regression guard for the sweep's naysayer backend hold handling (deploy/lib/NaysayerHold.ps1 and its
# wiring in deploy/run-conductor-scheduled.ps1).
#
# T-transient-naysayer-502-should-not-quarantine, design v2.1 (Bohr msg-11757 v1 / msg-11759 v2 /
# msg-11761 v2.1, go Einstein msg-11762). When mindwire-loop exits $NaysayerBackendHeldExitCode (16)
# the wrapper must:
#   * revert the LAUNCH, leave retry-pending alone and NOT quarantine (D-3a);
#   * keep ONE episode per thread whose first_at / deadline / attempts survive a change of reason
#     (Obj-1-2), and end it only on exit 0 / 2, quarantine or Clear-Quarantine (D-3b);
#   * judge the 6 h deadline on every tick, waiting or not, and never schedule past it (Obj-1-1),
#     and stop at 30 holds; the cap quarantines with failure_class=lexora_<reason> (D-4);
#   * send one host-wide notice once the oldest open episode is an hour old (D-4).
# The library is pure and dot-sourced here; the sweep's inline wiring is pinned on its AST / text.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot "deploy/lib/NaysayerHold.ps1")
$sweepScript = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
$sweepText = Get-Content -LiteralPath $sweepScript -Raw -Encoding utf8

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} — expected '{1}', got '{2}'" -f $Name, $Expected, $Actual) }
}
function Iso { param([datetime]$T) return $T.ToUniversalTime().ToString('o') }

# --- constants ------------------------------------------------------------------------------------
Check 'D-4: deadline is 6 h from the first hold' 6 $NaysayerHoldMaxWait.TotalHours
Check 'D-4: at most 30 holds' 30 $NaysayerHoldMaxAttempts
Check 'D-3: first wait 5 min' 5 $NaysayerHoldRetryBase.TotalMinutes
Check 'D-3: wait capped at 15 min (D-0: a hold starts no codex process)' 15 $NaysayerHoldRetryCap.TotalMinutes
Check 'D-4: notice after 1 h' 1 $NaysayerHoldNoticeAfter.TotalHours
Check 'D-4: one host-wide notice key' 'naysayer-hold' $NaysayerHoldNoticeKey
if ($sweepText -notmatch '(?m)^\$NaysayerBackendHeldExitCode\s*=\s*16\s*$') { $script:failures++; Write-Host '  FAIL  sweep: $NaysayerBackendHeldExitCode = 16' }
else { Write-Host '  PASS  sweep: $NaysayerBackendHeldExitCode = 16' }

# --- the payload row ------------------------------------------------------------------------------
$row = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = $null; detail = 'held' } | ConvertTo-Json -Compress
$p = Get-NaysayerHeldPayload -Output @('Traceback (most recent call last):', "MINDWIRE_NAYSAYER_HELD_PAYLOAD $row")
Check 'payload role' 'naysayer' $p.role
Check 'payload reason' 'quota_hold' $p.lexora_reason
Check 'payload without hold_until' '' $p.hold_until
Check 'unreadable payload -> unknown' 'unknown' (Get-NaysayerHeldPayload -Output @('MINDWIRE_NAYSAYER_HELD_PAYLOAD {bad')).lexora_reason
Check 'no payload row -> unknown' 'unknown' (Get-NaysayerHeldPayload -Output @('nothing')).lexora_reason
$bad = @{ lexora_reason = 'codex_failed' } | ConvertTo-Json -Compress
Check 'a non-transient reason is never taken as a hold reason' 'unknown' (Get-NaysayerHeldPayload -Output @("MINDWIRE_NAYSAYER_HELD_PAYLOAD $bad")).lexora_reason
Check 'the marker must open the line' 'unknown' (Get-NaysayerHeldPayload -Output @("echo MINDWIRE_NAYSAYER_HELD_PAYLOAD $row")).lexora_reason

# --- the schedule, the reason change and the deadline ----------------------------------------------
$t0 = [datetime]::new(2026, 12, 9, 7, 47, 0, [DateTimeKind]::Utc)
$st = @{}
$quota = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = '' }
$fail = @{ role = 'naysayer'; lexora_reason = 'failure_hold'; hold_until = '' }
$r1 = Update-NaysayerHoldEpisode -State $st -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $quota -NowUtc $t0
Check 'first hold: attempts 1' 1 $r1.attempts
Check 'first hold: first_at = now' (Iso $t0) $r1.first_at
Check 'first hold: deadline = first_at + 6 h' (Iso $t0.AddHours(6)) $r1.deadline
Check 'first hold: next attempt after 5 min' (Iso $t0.AddMinutes(5)) $r1.next_at
Check 'wait before next_at' 'wait' (Get-NaysayerHoldDisposition -State $st -Key 'p/t' -NowUtc $t0.AddMinutes(4))
Check 'retry at next_at' 'retry' (Get-NaysayerHoldDisposition -State $st -Key 'p/t' -NowUtc $t0.AddMinutes(5))
Check 'no episode -> none' 'none' (Get-NaysayerHoldDisposition -State $st -Key 'p/other' -NowUtc $t0)
$r2 = Update-NaysayerHoldEpisode -State $st -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $fail -NowUtc $t0.AddMinutes(5)
Check 'Obj-1-2: a reason change keeps first_at' (Iso $t0) $r2.first_at
Check 'Obj-1-2: a reason change keeps counting' 2 $r2.attempts
Check 'Obj-1-2: a reason change keeps the deadline' (Iso $t0.AddHours(6)) $r2.deadline
Check 'the last reason is recorded' 'failure_hold' $r2.last_reason
Check 'second wait 10 min' (Iso $t0.AddMinutes(15)) $r2.next_at
$r3 = Update-NaysayerHoldEpisode -State $st -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $quota -NowUtc $t0.AddMinutes(15)
Check 'third wait capped at 15 min' (Iso $t0.AddMinutes(30)) $r3.next_at

# Obj-1-1: a hold_until past the deadline never schedules past it, and the deadline is judged while
# waiting — the next tick at/after the deadline gets 'cap' without a launch.
$st2 = @{}
$late = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = (Iso $t0.AddDays(1)) }
$h = Update-NaysayerHoldEpisode -State $st2 -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $late -NowUtc $t0
Check 'Obj-1-1: next_at = min(hold_until, deadline)' (Iso $t0.AddHours(6)) $h.next_at
Check 'Obj-1-1: waiting just before the deadline' 'wait' (Get-NaysayerHoldDisposition -State $st2 -Key 'p/t' -NowUtc $t0.AddHours(6).AddSeconds(-1))
Check 'Obj-1-1: cap at the deadline, while still waiting' 'cap' (Get-NaysayerHoldDisposition -State $st2 -Key 'p/t' -NowUtc $t0.AddHours(6))
$soon = @{ role = 'naysayer'; lexora_reason = 'quota_hold'; hold_until = (Iso $t0.AddMinutes(40)) }
$st3 = @{}
Check 'a hold_until inside the deadline is waited for' (Iso $t0.AddMinutes(40)) (Update-NaysayerHoldEpisode -State $st3 -Key 'k' -Project 'p' -ThreadId 't' -Payload $soon -NowUtc $t0).next_at

# The 30-hold cap.
$st4 = @{}
$now = $t0
$rec = $null
for ($i = 1; $i -le 30; $i++) {
    $rec = Update-NaysayerHoldEpisode -State $st4 -Key 'k' -Project 'p' -ThreadId 't' -Payload $quota -NowUtc $now
    if ($i -lt 30) { Check "hold $i is under the cap" $false (Test-NaysayerHoldCapReached -Record $rec -NowUtc $now) }
    $now = $now.AddMinutes(1)
}
Check 'the 30th hold reaches the cap' $true (Test-NaysayerHoldCapReached -Record $rec -NowUtc $now)
Check '30 holds -> cap on the next tick, before the deadline' 'cap' (Get-NaysayerHoldDisposition -State $st4 -Key 'k' -NowUtc $now)
Check 'an unreadable deadline counts as passed (fail-closed)' $true (Test-NaysayerHoldCapReached -Record @{ attempts = 1; deadline = '' } -NowUtc $t0)

# --- end of episode (D-3b) -----------------------------------------------------------------------------
foreach ($c in 0, 2) { Check "exit $c ends the episode" $true (Test-NaysayerHoldEpisodeOver -ExitCode $c) }
foreach ($c in 1, 7, 11, 13, 15, 16) { Check "exit $c keeps the episode" $false (Test-NaysayerHoldEpisodeOver -ExitCode $c) }
$st5 = @{ 'a' = @{ first_at = (Iso $t0) }; 'b' = @{ first_at = (Iso $t0) } }
$gone = Remove-NaysayerHoldNotCandidates -State $st5 -CandidateKeys @('a')
Check 'a thread that left the sweep (or is quarantined) ends its episode' 'b' ($gone -join ',')
Check 'the remaining episode stays' $true $st5.ContainsKey('a')

# --- failure class and the cap message (D-4 / D-5) ----------------------------------------------------
Check 'cap failure_class quota_hold' 'lexora_quota_hold' (Get-NaysayerHoldFailureClass -Record @{ last_reason = 'quota_hold' })
Check 'cap failure_class failure_hold' 'lexora_failure_hold' (Get-NaysayerHoldFailureClass -Record @{ last_reason = 'failure_hold' })
Check 'cap failure_class of an unreadable reason' 'unknown' (Get-NaysayerHoldFailureClass -Record @{ last_reason = 'unknown' })
$msg = Get-NaysayerHoldCapMessage -Key 'p/t' -Record $rec -NowUtc $now
Check 'cap message names the reason' $true ($msg -like '*lexora_reason=quota_hold*')
Check 'cap message names the 30-hold cap' $true ($msg -like '*30 回の上限*')
Check 'cap message names Clear-Quarantine' $true ($msg -like '*Clear-Quarantine.ps1*')

# --- the one-hour notice ---------------------------------------------------------------------------------
$st6 = @{}
[void](Update-NaysayerHoldEpisode -State $st6 -Key 'p/a' -Project 'p' -ThreadId 'a' -Payload $quota -NowUtc $t0)
[void](Update-NaysayerHoldEpisode -State $st6 -Key 'p/b' -Project 'p' -ThreadId 'b' -Payload $fail -NowUtc $t0.AddMinutes(20))
Check 'no notice before an hour' $null (Get-NaysayerHoldNotice -State $st6 -NowUtc $t0.AddMinutes(59))
$n1 = Get-NaysayerHoldNotice -State $st6 -NowUtc $t0.AddHours(1)
Check 'notice at an hour' 'naysayer-hold' $n1.key
Check 'notice signature = earliest first_at' (Iso $t0) $n1.signature
Check 'notice lists every waiting thread' $true (($n1.message -like '*p/a*') -and ($n1.message -like '*p/b*'))
Check 'notice names the reasons' $true (($n1.message -like '*quota_hold*') -and ($n1.message -like '*failure_hold*'))
$n2 = Get-NaysayerHoldNotice -State $st6 -NowUtc $t0.AddHours(2)
Check 'same episodes -> same signature (sent once)' $n1.signature $n2.signature
Check 'no episodes -> no notice' $null (Get-NaysayerHoldNotice -State @{} -NowUtc $t0)
# PR-gate r1 #1: the oldest member ending does not start a new notice; only an empty set does.
$st7 = @{}
[void](Update-NaysayerHoldEpisode -State $st7 -Key 'p/a' -Project 'p' -ThreadId 'a' -Payload $quota -NowUtc $t0)
[void](Update-NaysayerHoldEpisode -State $st7 -Key 'p/b' -Project 'p' -ThreadId 'b' -Payload $quota -NowUtc $t0.AddMinutes(20))
Check 'a joining episode inherits the open set_id' (Iso $t0) $st7['p/b'].set_id
$m1 = Get-NaysayerHoldNotice -State $st7 -NowUtc $t0.AddHours(1)
[void]$st7.Remove('p/a')
$m2 = Get-NaysayerHoldNotice -State $st7 -NowUtc $t0.AddMinutes(80)
Check 'notice: removing the oldest member keeps the signature' $m1.signature $m2.signature
[void](Update-NaysayerHoldEpisode -State $st7 -Key 'p/b' -Project 'p' -ThreadId 'b' -Payload $quota -NowUtc $t0.AddMinutes(90))
Check 'notice: a later hold of an open member keeps its set_id' (Iso $t0) $st7['p/b'].set_id
[void]$st7.Remove('p/b')
[void](Update-NaysayerHoldEpisode -State $st7 -Key 'p/c' -Project 'p' -ThreadId 'c' -Payload $quota -NowUtc $t0.AddHours(3))
$m3 = Get-NaysayerHoldNotice -State $st7 -NowUtc $t0.AddHours(4)
Check 'notice: after the set emptied, a new episode starts a new signature' (Iso $t0.AddHours(3)) $m3.signature
$rt = ConvertTo-NaysayerHoldState -State (($st7 | ConvertTo-Json -Depth 5) | ConvertFrom-Json)
Check 'round-trip keeps set_id' (Iso $t0.AddHours(3)) $rt['p/c'].set_id

# --- the exit-16 transition (Invoke-NaysayerHeldTransition; PR-gate r1 #5) ------------------------------
# Failed revert: nothing changes, the generic exit-1 path takes it.
$tsH = @{}; $tsP = @{ 'p/t' = @{ attempt = 1 } }
$tr = Invoke-NaysayerHeldTransition -RevertOk $false -HoldState $tsH -PendingRetries $tsP -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $quota -NowUtc $t0
Check 'transition: a failed revert is not handled' $false $tr.handled
Check 'transition: a failed revert records no episode' 0 $tsH.Count
Check 'transition: a failed revert leaves the pending retry' $true $tsP.ContainsKey('p/t')
Check 'transition: a failed revert is not a cap' $false $tr.cap
# Reverted, with a pending retry: retry kept (un-counted), episode recorded, no cap.
$tr = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsH -PendingRetries $tsP -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $quota -NowUtc $t0
Check 'transition: a reverted hold is handled' $true $tr.handled
Check 'transition: a pending retry is reported kept' $true $tr.retry_kept
Check 'transition: a pending retry is reported pending' $true $tr.retry_was_pending
Check 'transition: the pending retry stays in place' $true $tsP.ContainsKey('p/t')
Check 'transition: the hold is recorded' 1 $tsH['p/t'].attempts
Check 'transition: the record is returned' 'quota_hold' $tr.record.last_reason
Check 'transition: one hold is not a cap' $false $tr.cap
# Reverted, no pending retry: nothing to un-count.
$tsH2 = @{}
$tr = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsH2 -PendingRetries @{} -Key 'p/u' -Project 'p' -ThreadId 'u' -Payload $fail -NowUtc $t0
Check 'transition: no pending retry -> retry_kept false' $false $tr.retry_kept
Check 'transition: no pending retry -> retry_was_pending false' $false $tr.retry_was_pending
Check 'transition: no pending retry -> still recorded' 1 $tsH2['p/u'].attempts
# The hold that reaches the deadline: cap, episode ended, pending retry dropped.
$tr = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsH -PendingRetries $tsP -Key 'p/t' -Project 'p' -ThreadId 't' -Payload $fail -NowUtc $t0.AddHours(6)
Check 'transition: the hold at the deadline is a cap' $true $tr.cap
Check 'transition: the cap ends the episode' $false $tsH.ContainsKey('p/t')
Check 'transition: the cap drops the pending retry' $false $tsP.ContainsKey('p/t')
Check 'transition: the cap still un-counts the reverted retry launch' $true $tr.retry_was_pending
Check 'transition: the cap does not report the retry as kept (r2 #2)' $false $tr.retry_kept
# PR-gate r2 #1: A (notified, then quarantined this sweep, not yet removed) is not a set member.
$tsA = @{}; $tsAP = @{}
[void](Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsA -PendingRetries $tsAP -Key 'p/a' -Project 'p' -ThreadId 'a' -Payload $quota -NowUtc $t0)
$trB = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsA -PendingRetries $tsAP -Key 'p/b' -Project 'p' -ThreadId 'b' -Payload $quota -NowUtc $t0.AddHours(2) -EndedKeys @('p/a')
Check 'set: an ended (quarantined) episode is not inherited' (Iso $t0.AddHours(2)) $trB.record.set_id
[void]$tsA.Remove('p/a')
Check 'set: the later notice has a new signature' (Iso $t0.AddHours(2)) (Get-NaysayerHoldNotice -State $tsA -NowUtc $t0.AddHours(3)).signature
$trC = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsA -PendingRetries $tsAP -Key 'p/c' -Project 'p' -ThreadId 'c' -Payload $quota -NowUtc $t0.AddHours(2.5)
Check 'set: a live member is still inherited' (Iso $t0.AddHours(2)) $trC.record.set_id
Check 'transition: the cap record carries the last reason' 'lexora_failure_hold' (Get-NaysayerHoldFailureClass -Record $tr.record)
# The 30th hold: cap by count.
$tsH3 = @{}; $t30 = $null
for ($n = 1; $n -le 30; $n++) { $t30 = Invoke-NaysayerHeldTransition -RevertOk $true -HoldState $tsH3 -PendingRetries @{} -Key 'p/v' -Project 'p' -ThreadId 'v' -Payload $quota -NowUtc $t0.AddMinutes($n) }
Check 'transition: the 30th hold is a cap' $true $t30.cap
Check 'transition: the 30th hold record counts 30' 30 $t30.record.attempts

# --- the state round-trips through the JSON file (Get-JsonState turns ISO strings into [datetime]) ------
$json = $st6 | ConvertTo-Json -Depth 5
$back = ConvertTo-NaysayerHoldState -State ($json | ConvertFrom-Json)
Check 'round-trip keeps first_at' (Iso $t0) $back['p/a'].first_at
Check 'round-trip keeps the deadline' (Iso $t0.AddHours(6)) $back['p/a'].deadline
Check 'round-trip keeps attempts' 1 $back['p/a'].attempts
Check 'round-trip keeps the reason' 'failure_hold' $back['p/b'].last_reason
$noDeadline = ConvertTo-NaysayerHoldState -State @{ 'k' = @{ first_at = (Iso $t0); attempts = 2 } }
Check 'a record without a deadline gets first_at + 6 h' (Iso $t0.AddHours(6)) $noDeadline['k'].deadline

# --- the sweep wiring (text order; the inline loop cannot be dot-sourced) ---------------------------------
function Index-Of { param([string]$Needle) return $sweepText.IndexOf($Needle) }
$dot = Index-Of ". (Join-Path `$PSScriptRoot 'lib/NaysayerHold.ps1')"
Check 'sweep dot-sources the library' $true ($dot -ge 0)
$branch = Index-Of 'if ($code -eq $NaysayerBackendHeldExitCode) {'
$generic = Index-Of "            `$dispositions[`$cand.key] = 'failed'"
Check 'exit-16 branch exists' $true ($branch -ge 0)
Check 'D-3a: exit-16 branch is above the generic non-zero branch' $true ($branch -ge 0 -and $generic -gt $branch)
$branchText = $sweepText.Substring($branch, $generic - $branch)
Check 'D-3a: the exit-16 branch reverts the LAUNCH' $true ($branchText -like '*Invoke-HeadSkipRevertLaunch*')
Check 'D-4: the cap quarantines with the lexora failure class' $true ($branchText -like '*Get-NaysayerHoldFailureClass*')
Check 'D-3a: the exit-16 branch never registers a retry failure' $false ($branchText -like '*Register-CandidateFailure*')
# PR-gate r1 #5: minimal wiring of the helper; the behaviour is tested on the helper below.
Check 'D-3a: the branch hands the revert result to the transition' $true $branchText.Contains('Invoke-NaysayerHeldTransition -RevertOk ([bool]$revert.ok)')
Check 'D-3a: the branch passes the live retry-pending table' $true ($branchText -like '*-PendingRetries $retryState.pending*')
Check 'D-3a: a reverted retry launch is un-counted' $true ($branchText -match 'if \(\$nhT\.retry_was_pending\) \{\s*\$retryLaunched--')
Check 'r2 #1: the branch passes the quarantined keys as ended' $true $branchText.Contains('-EndedKeys @($quarantineState.Keys)')
Check 'D-4: a cap transition writes a quarantine record' $true ($branchText -match 'if \(\$nhT\.cap\) \{[\s\S]*?\$quarantineState\[\$cand\.key\] = New-QuarantineRecord')
$handledEnd = $branchText.IndexOf('Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState')
$warnAt = $branchText.IndexOf('WARN naysayer-held')
Check 'D-3a: the handled path continues before the failed-revert WARN' $true ($handledEnd -ge 0 -and $warnAt -gt $handledEnd -and ($branchText.Substring($handledEnd, $warnAt - $handledEnd) -match '\bcontinue\b'))
Check 'D-3a: nothing between the failed-revert WARN and the generic branch skips it' $false ($warnAt -ge 0 -and ($branchText.Substring($warnAt) -match '\b(continue|break|return)\b'))
$preLaunch = Index-Of 'Get-NaysayerHoldDisposition -State $naysayerHoldState'
$commitLaunch = Index-Of 'Invoke-HeadSkipCommitLaunch -'
Check 'Obj-1-1: the deadline is judged before the launch commit' $true ($preLaunch -ge 0 -and $commitLaunch -gt $preLaunch)
Check 'D-3b: exit 0 / 2 end the episode in the sweep' $true ((Index-Of 'Test-NaysayerHoldEpisodeOver -ExitCode $code') -ge 0)
Check 'D-3b: a quarantined thread has no episode' $true ((Index-Of '-not $quarantineState.ContainsKey($_.key)') -ge 0)

# PR-gate r1 #2: the cap is judged before every other candidate-level wait.
$capSite = Index-Of "if (`$nhDisposition -eq 'cap') {"
foreach ($w in @("`$dispositions[`$cand.key] = 'dirty-clone-skip'", "`$dispositions[`$cand.key] = 'dirty-clone-parked'",
                 "`$dispositions[`$cand.key] = 'preflight-deferred-skipped'", "`$dispositions[`$cand.key] = 'spawn-refused-wait'")) {
    $wi = Index-Of $w
    Check "r1 #2: the cap is judged before $w" $true ($capSite -ge 0 -and $wi -gt $capSite)
}
# PR-gate r1 #3/#4: one sweep-level notice and quarantine cleanup, after the loop, before the flush.
$sweepNh = Index-Of '$nhQuarantined = @($naysayerHoldState.Keys | Where-Object { $quarantineState.ContainsKey($_) })'
$flush = Index-Of '$mergedQuarantine = Merge-StateForWrite -Memory $quarantineState'
Check 'r1 #4: every quarantine ends its episode before quarantine.json is flushed' $true ($sweepNh -ge 0 -and $flush -gt $sweepNh)
$noticeCalls = ([regex]::Matches($sweepText, 'Get-NaysayerHoldNotice -State')).Count
Check 'r1 #3: the notice is evaluated at one sweep-level site only' 1 $noticeCalls
Check 'r1 #3: that site follows the episode cleanup' $true ((Index-Of 'Get-NaysayerHoldNotice -State') -gt $sweepNh)

if ($script:failures -gt 0) { Write-Host "$($script:failures) failure(s)"; exit 1 }
Write-Host "all passed"
exit 0
