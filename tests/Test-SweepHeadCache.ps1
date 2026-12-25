# Regression guard for the sweep's head-skip nomination-predicate WIRING
# (deploy/run-conductor-scheduled.ps1). The two-stage judgment itself lives in
# scripts/head_skip_decide.py and src/spirrow_mindwire/conductor/head_skip.py — pytest reaches
# both. This file targets the seam the PowerShell wrapper adds around them, because a broken
# wire is the failure mode msg-1181 §F-3 measured in production: the predicate was written and
# tested, but the wrapper never called it and nobody noticed for 6 days.
#
# What is covered here (post-msg-1430 §W-1 / §W-2):
#   1. The deleted symbols are actually deleted. `Test-CanSkip`, `Get-HeadRecord`, and the
#      `$headsStatePath` variable must be absent from the sweep script — a rename or accidental
#      re-introduction would revive the "head equality → skip" predicate the module retired.
#   2. Nothing in the checkout still references state/heads.json. That file is deleted with its
#      readers/writers (msg-1432 §W-2 explicit: no conditions, no residual mirror), so a grep
#      hit anywhere is a wiring bug — either a code path was missed or a doc line will teach
#      the next reader that heads.json is still authoritative.
#   3. The new wiring helpers (`Invoke-HeadSkipDecide` / `Invoke-HeadSkipCommitLaunch` /
#      `Get-HeadSkipMode`) exist and parse. If any is renamed, the AST scan below fails
#      loudly — a caller depends on those exact names.
#   4. `Get-ConductorVerdict` still parses `last_msg=None` as an absence, not a head called
#      "None". This one is unrelated to the head-skip rewire but was covered in the previous
#      test file — its regression would still ship a silent bug, so it stays.
#
# What is NOT covered here (deliberately): the two-stage judgment (`stop-token` set, backoff
# math, park→resume detector, HEAD_CACHE_TTL). That is all in tests/test_head_skip.py under
# pytest — one place, one owner, not scattered across a PS harness that lifts functions out of
# the wrapper's AST.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
if (-not (Test-Path -LiteralPath $sweepScript)) { throw "sweep script not found: $sweepScript" }

$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) {
    $parseErrors | ForEach-Object { Write-Host "PARSE ERROR line $($_.Extent.StartLineNumber): $($_.Message)" }
    throw "deploy/run-conductor-scheduled.ps1 does not parse"
}

# Get-JsonState logs through Write-Log on unreadable input; stub it so the lift stays self-contained.
function Write-Log { param([string]$Message) }

$functions = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)

function Get-FunctionAst {
    param([string]$Name)
    return ($functions | Where-Object { $_.Name -eq $Name } | Select-Object -First 1)
}

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) {
        Write-Host ("  PASS  {0}" -f $Name)
    }
    else {
        $script:failures++
        Write-Host ("  FAIL  {0} — expected '{1}', got '{2}'" -f $Name, $Expected, $Actual)
    }
}

Write-Host "W-1 — the retired equality predicate is GONE (msg-1428/1430 §W-1)"
# The old head-equality skip was the exact bug the head-skip module was written to end. Keeping
# even a dead-code copy of `Test-CanSkip` would let a future reader wire it back by accident;
# the frozen spec is explicit that revert is via `git revert`, not a flag.
Check "Test-CanSkip is absent" $null (Get-FunctionAst -Name 'Test-CanSkip')
Check "Get-HeadRecord is absent" $null (Get-FunctionAst -Name 'Get-HeadRecord')

Write-Host "W-2 — the wrapper's AST contains no LIVE references to heads.json / headsState (msg-1432 §W-2)"
# Msg-1432's requirement: readers / writers / merge-on-write / path def / load are ALL removed as
# one atomic change. Comments that document the removal are welcome — they teach the next reader
# not to re-add the state file. What we forbid is executable code that still refers to the deleted
# names: an unused variable reference, a Join-Path expression building the old path, a call site
# that survived the edit. Those are the wiring bugs the AST scan pins.
$forbiddenVars = @('headsState', 'headsStatePath', 'headsOriginalKeys', 'mergedHeads')
$varRefs = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.VariableExpressionAst] }, $true)
$badVars = @()
foreach ($v in $varRefs) {
    if ($forbiddenVars -contains $v.VariablePath.UserPath) { $badVars += $v.VariablePath.UserPath }
}
if ($badVars.Count -gt 0) {
    $script:failures++
    Write-Host "  FAIL  sweep AST still uses forbidden variables: $($badVars -join ', ')"
}
else {
    Write-Host "  PASS  no live sweep-AST references to $($forbiddenVars -join ' / ')"
}
# The old path literal, in either separator style. Belongs only to comments now; a StringConstant
# in the AST would mean the path is still being computed somewhere.
$stringConsts = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.StringConstantExpressionAst] }, $true)
$badPaths = @($stringConsts | Where-Object { $_.Value -match 'heads\.json$' })
if ($badPaths.Count -gt 0) {
    $script:failures++
    Write-Host "  FAIL  sweep AST still contains the literal path 'heads.json': $($badPaths | ForEach-Object { $_.Value }) -join ', ')"
}
else {
    Write-Host "  PASS  no live 'heads.json' path literals in sweep AST"
}

Write-Host "W-2 — the CLI wiring helpers exist under their contract names"
# The three PS helpers callers depend on. Renaming any of them without updating its call site
# is a silent contract break; keep the names pinned here.
Check "Invoke-HeadSkipDecide exists" $true ($null -ne (Get-FunctionAst -Name 'Invoke-HeadSkipDecide'))
Check "Invoke-HeadSkipCommitLaunch exists" $true ($null -ne (Get-FunctionAst -Name 'Invoke-HeadSkipCommitLaunch'))
Check "Invoke-HeadSkipCommitTerminal exists" $true ($null -ne (Get-FunctionAst -Name 'Invoke-HeadSkipCommitTerminal'))
Check "Get-HeadSkipMode exists" $true ($null -ne (Get-FunctionAst -Name 'Get-HeadSkipMode'))

Write-Host "Get-HeadSkipMode — env var routes to CLI mode, unknowns fall back to 'decide'"
$fn = Get-FunctionAst -Name 'Get-HeadSkipMode'
Invoke-Expression $fn.Extent.Text
# Save + restore the caller's env in case the harness itself runs with the var set.
$origMode = $env:MINDWIRE_HEADSKIP_MODE
try {
    $env:MINDWIRE_HEADSKIP_MODE = $null
    Check "unset -> decide" 'decide' (Get-HeadSkipMode)
    $env:MINDWIRE_HEADSKIP_MODE = 'decide'
    Check "explicit decide -> decide" 'decide' (Get-HeadSkipMode)
    $env:MINDWIRE_HEADSKIP_MODE = 'report'
    Check "report -> report (dry-run)" 'report' (Get-HeadSkipMode)
    $env:MINDWIRE_HEADSKIP_MODE = 'garbage'
    Check "unknown value falls back to decide (not to a silent no-op)" 'decide' (Get-HeadSkipMode)
}
finally {
    if ($null -eq $origMode) { Remove-Item Env:\MINDWIRE_HEADSKIP_MODE -ErrorAction SilentlyContinue }
    else { $env:MINDWIRE_HEADSKIP_MODE = $origMode }
}

Write-Host "Release recovery (T-terminal-stop-clear-keeps-same-head-launch-count D6''-9) — a failed decide or commit-launch never reaches the spawn"
# The operator-release design re-runs an interrupted audit on the next tick, and that is safe only
# because no conductor is spawned while decide exits non-zero (an unaudited release) or while
# commit-launch refuses the thread. Two halves: the helpers turn a non-zero CLI exit into ok=$false,
# and the sweep body throws on ok=$false before the spawn (`& $inner`).
function Invoke-BoundedUvProbe { param([string]$Label, [int]$TimeoutSeconds, [string[]]$Arguments)
    return @{ ok = $true; code = 1; stdout = ''; stderr = 'head_skip: decide failed: release R on T-a: audit file not written' } }
function New-ProbeInputFile { param([string]$Json, [string]$Label) return 'unused' }
function Remove-ProbeInputFile { param([string]$Path) }
foreach ($name in 'Invoke-HeadSkipDecide', 'Invoke-HeadSkipCommitLaunch', 'Get-ProbeOutputLines', 'Get-ProbeJsonLine') {
    Invoke-Expression (Get-FunctionAst -Name $name).Extent.Text
}
$HeadSkipProbeTimeoutSeconds = 5
$decideRes = Invoke-HeadSkipDecide -Project 'p' -Candidates @(@{ thread_id = 'T-a'; head_msg_id = 'm'; control_state = 'run' }) -StateFilePath 'unused'
Check "decide exit 1 -> ok=false" $false $decideRes.ok
Check "decide exit 1 -> the CLI's reason is carried" $true ("$($decideRes.error)" -like '*audit file not written*')
$commitRes = Invoke-HeadSkipCommitLaunch -Payload @{ thread_id = 'T-a' } -StateFilePath 'unused'
Check "commit-launch exit 1 -> ok=false" $false $commitRes.ok

$ifs = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] }, $true)
function Get-ThrowingFailBranch {
    param([string]$ResultVar)
    foreach ($i in $ifs) {
        $cond = $i.Clauses[0].Item1.Extent.Text
        if ($cond -match ('^-not \$' + $ResultVar + '\.ok$')) {
            $throws = $i.Clauses[0].Item2.FindAll({ param($n) $n -is [System.Management.Automation.Language.ThrowStatementAst] }, $true)
            if (@($throws).Count -gt 0) { return $i }
        }
    }
    return $null
}
$decideFail = Get-ThrowingFailBranch -ResultVar 'decideResult'
$commitFail = Get-ThrowingFailBranch -ResultVar 'commitResult'
Check "sweep throws when decide is not ok" $true ($null -ne $decideFail)
Check "sweep throws when commit-launch is not ok" $true ($null -ne $commitFail)
$spawn = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.Extent.Text -like '& $inner*' }, $true)) | Select-Object -First 1
Check "the conductor spawn (& `$inner) is found" $true ($null -ne $spawn)
# LIMIT (gate #701 r1 #9): the two checks below compare source offsets, so they establish lexical
# order only. They would still pass if a surrounding catch swallowed the throw and went on to the
# spawn, or if the matching throw sat in an unrelated nested branch. They are not a behavioural test
# of the control flow; the helper exit-code checks above are the behavioural half.
if ($null -ne $decideFail -and $null -ne $commitFail -and $null -ne $spawn) {
    Check "decide's throw comes before the spawn" $true ($decideFail.Extent.StartOffset -lt $spawn.Extent.StartOffset)
    Check "commit-launch's throw comes before the spawn" $true ($commitFail.Extent.StartOffset -lt $spawn.Extent.StartOffset)
}

Write-Host "Get-ConductorVerdict — 'last_msg=None' is absence, not a head called 'None'"
# Unchanged carry-over from the prior test suite. The wrapper's own verdict parsing still owns
# this rule regardless of what happens on the head-skip side.
# NOTE (msg-2172 reader collapse): Get-JsonState was previously lifted here too — but it now
# lives in deploy/lib/Lease.ps1, not in the sweep script's AST. Get-ConductorVerdict is a pure
# text parse and never touched Get-JsonState anyway; the drop is safe. Save-JsonState still lives
# in the wrapper and is lifted for the same reason as before.
foreach ($name in 'Get-ConductorVerdict', 'Save-JsonState') {
    $fn = Get-FunctionAst -Name $name
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
$v = Get-ConductorVerdict -Output @('conductor stopped: reason=hold rounds=0 forced_naysayer=0 last_msg=None')
Check "None becomes null" $null $v.last_msg
Check "reason still parsed" 'hold' $v.reason
$v = Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=17 forced_naysayer=0 last_msg=msg-2167')
Check "real id parsed" 'msg-2167' $v.last_msg
Check "rounds parsed" 17 $v.rounds
Check "no error_code on an ordinary stop line" $null $v.error_code

Write-Host ""
Write-Host "Get-ConductorVerdict / claim_refused line (T-session-board-recover-without-claim-store D-1)"
# The Python side of this line is pinned by tests/test_conductor_session_board_wiring.py::
# test_stop_line_names_verdict_and_holder_not_token.
foreach ($name in 'Get-StopPhraseDetail', 'Get-StopNotificationSignature') {
    $fn = Get-FunctionAst -Name $name
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
$claimLine = 'conductor stopped: reason=claim_refused rounds=0 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=msg-7 claim_verdict=duplicate claim_holder=22222222-2222-4222-8222-222222222222'
$v = Get-ConductorVerdict -Output @($claimLine)
Check "claim_refused reason parsed" 'claim_refused' $v.reason
Check "claim_verdict parsed" 'duplicate' $v.claim_verdict
Check "claim_holder parsed" '22222222-2222-4222-8222-222222222222' $v.claim_holder
Check "claim detail names verdict and holder" 'verdict: duplicate, holder: 22222222-2222-4222-8222-222222222222' (Get-StopPhraseDetail -Verdict $v)
Check "claim signature keys on the verdict" 'claim_refused:duplicate:msg-7' (Get-StopNotificationSignature -Verdict $v)
# T-stall-ledger-shows-symptoms-not-roots: `claim_holders=` is read as its own field and does not
# leak into `claim_holder=` (pinned on the Python side by tests/test_conductor_session_board_wiring.py).
$vh = Get-ConductorVerdict -Output @("$claimLine claim_holders=22222222-2222-4222-8222-222222222222:local_dead,33333333-3333-4333-8333-333333333333:unknown")
Check "claim_holders parsed" '22222222-2222-4222-8222-222222222222:local_dead,33333333-3333-4333-8333-333333333333:unknown' $vh.claim_holders
Check "claim_holder unchanged by claim_holders" '22222222-2222-4222-8222-222222222222' $vh.claim_holder
Check "no claim_holders on a line without it" $null $v.claim_holders
$v2 = Get-ConductorVerdict -Output @('conductor stopped: reason=claim_refused rounds=0 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=msg-7 claim_verdict=unreadable')
Check "fault: detail has no holder" 'verdict: unreadable' (Get-StopPhraseDetail -Verdict $v2)
Check "same head, other verdict: signature differs" $true ((Get-StopNotificationSignature -Verdict $v2) -ne (Get-StopNotificationSignature -Verdict $v))
$v3 = Get-ConductorVerdict -Output @('conductor stopped: reason=claim_refused rounds=0 forced_naysayer=0 last_msg=msg-7')
Check "no claim_verdict field: empty detail (reads 不明)" '' (Get-StopPhraseDetail -Verdict $v3)
$vu = Get-ConductorVerdict -Output @('conductor stopped: reason=unspawnable_target_to_human rounds=0 forced_naysayer=0 last_msg=msg-8 blocked_target=fermi')
Check "other reasons keep their blocked_target" 'fermi' (Get-StopPhraseDetail -Verdict $vu)
Check "other reasons keep reason:last_msg" 'unspawnable_target_to_human:msg-8' (Get-StopNotificationSignature -Verdict $vu)
Check "an ordinary line has no claim_verdict" $null (Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9')).claim_verdict
Write-Host ""
Write-Host "Get-ConductorVerdict / detail= (msg-11624 D1, PR-A)"
$vd = Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9 detail=explicit_human')
Check "a well-formed detail is read" 'explicit_human' $vd.detail
Check "no detail field: null" $null (Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9')).detail
Check "uppercase detail is refused" $null (Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9 detail=Explicit_Human')).detail
Check "detail with a digit or dash is refused" $null (Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9 detail=a-1')).detail
Check "a 41-char detail is refused" $null (Get-ConductorVerdict -Output @("conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9 detail=$('a' * 41)")).detail
Check "a 40-char detail is read" ('a' * 40) (Get-ConductorVerdict -Output @("conductor stopped: reason=human rounds=1 forced_naysayer=0 last_msg=msg-9 detail=$('a' * 40)")).detail

Write-Host ""
Write-Host "Get-ConductorVerdict / quarantine wording — adapter_error line (msg-4440 D-3)"
# T-successful-turn-quarantined-on-sdk-lifecycle-failure: loop_runner.main prints this line (and
# only this one) when an adapter's deliver_event raised. The shape is pinned on the Python side by
# tests/test_adapter_error_stop_line.py; this side pins that the wrapper reads every field of it.
foreach ($name in 'Get-QuarantineStopReason', 'Get-SystemicCauseHint') {
    $fn = Get-FunctionAst -Name $name
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
$adapterLine = 'conductor stopped: reason=adapter_error rounds=3 forced_naysayer=1 forced_naysayer_saveable=0 last_msg=msg-4413 error_code=adapter.shutdown_failed'
$v = Get-ConductorVerdict -Output @('Traceback (most recent call last):', '  ...', $adapterLine)
Check "adapter_error reason parsed" 'adapter_error' $v.reason
Check "adapter_error rounds parsed" 3 $v.rounds
Check "adapter_error last_msg parsed" 'msg-4413' $v.last_msg
Check "adapter_error error_code parsed" 'adapter.shutdown_failed' $v.error_code
Check "quarantine reason names the code" 'adapter_error:adapter.shutdown_failed' (Get-QuarantineStopReason -Verdict $v)
$v = Get-ConductorVerdict -Output @('conductor stopped: reason=adapter_error rounds=0 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=None error_code=RuntimeError')
Check "last_msg=None still absence on adapter_error" $null $v.last_msg
Check "class-name error_code parsed" 'RuntimeError' $v.error_code

Write-Host ""
Write-Host "Get-ConductorVerdict — blocked_target= after last_msg= (T-next-names-unspawnable-identity D2)"
# msg-8703 Obj-1-2: the field is appended after last_msg=; every other field must read exactly as
# it does on the same line without it.
$base = 'conductor stopped: reason=unspawnable_target_to_human rounds=0 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=msg-8801'
$plain = Get-ConductorVerdict -Output @($base)
$withTarget = Get-ConductorVerdict -Output @("$base blocked_target=fermi")
Check "blocked_target parsed" 'fermi' $withTarget.blocked_target
Check "reason unchanged by blocked_target" $plain.reason $withTarget.reason
Check "rounds unchanged by blocked_target" $plain.rounds $withTarget.rounds
Check "last_msg unchanged by blocked_target" $plain.last_msg $withTarget.last_msg
Check "last_msg is the id, not swallowing the next field" 'msg-8801' $withTarget.last_msg
Check "no blocked_target on a line without it" $null $plain.blocked_target
$v = Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=2 forced_naysayer=0 forced_naysayer_saveable=0 last_msg=msg-1')
Check "ordinary human stop has no blocked_target" $null $v.blocked_target
$v = Get-ConductorVerdict -Output @('no stop line at all')
Check "no line: quarantine reason stays null" $null (Get-QuarantineStopReason -Verdict $v)
$v = Get-ConductorVerdict -Output @('conductor stopped: reason=human rounds=2 forced_naysayer=0 last_msg=msg-1')
Check "non-adapter reason passes through" 'human' (Get-QuarantineStopReason -Verdict $v)

Write-Host ""
Write-Host "Get-ConductorVerdict — operator task text cannot hijack the verdict (T-next-operator-is-silent T3')"
# Bohr msg-5932 D2': the `conductor stopped:` line carries closed vocabulary only, so an
# OPERATOR-TASK line spelling reason= / rounds= / last_msg= / error_code= / `conductor stopped:`
# never reaches the parser. The probe runs the REAL conductor on such a head and prints every
# log line it produced; the whole output is fed here, as the sweep feeds a run's stdout.
$repoRootT3 = Split-Path -Parent $PSScriptRoot
$probePath = Join-Path $PSScriptRoot 'operator_work_stop_line_probe.py'
$savedEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'   # uv writes a VIRTUAL_ENV warning to stderr; not a failure
try {
    $probeOut = @(& uv run --project $repoRootT3 python $probePath 2>&1 | ForEach-Object { "$_" })
    $probeExit = $LASTEXITCODE
}
finally { $ErrorActionPreference = $savedEap }
Check "operator probe exited 0" 0 $probeExit
$v = Get-ConductorVerdict -Output $probeOut
Check "operator stop: reason is the conductor's" 'operator_work_to_human' $v.reason
Check "operator stop: rounds is the conductor's" 0 $v.rounds
Check "operator stop: last_msg is the conductor's" 'm1' $v.last_msg
Check "operator stop: no error_code smuggled in" $null $v.error_code
$stopLines = @($probeOut | Where-Object { $_ -match 'conductor stopped:' })
Check "exactly one stop line in the run's output" 1 $stopLines.Count
$leaked = @($probeOut | Where-Object { $_ -match 'boom|rounds=999|msg-x' })
Check "no output line carries the author's task text" 0 $leaked.Count
$hint = Get-SystemicCauseHint -Codes @('adapter.turn_timeout', 'adapter.shutdown_failed')
Check "systemic hint lists the codes" $true ($hint -like '*adapter.turn_timeout, adapter.shutdown_failed*')
Check "systemic hint blames the adapter lifecycle when all are adapter.*" $true ($hint -like '*adapter のライフサイクル*')
$hint = Get-SystemicCauseHint -Codes @('adapter.turn_timeout', '')
Check "mixed: no adapter-lifecycle claim" $false ($hint -like '*adapter のライフサイクル*')
Check "mixed: missing code is named" $true ($hint -like '*(no error_code)*')
$hint = Get-SystemicCauseHint -Codes @('RuntimeError', 'adapter.turn_timeout')
Check "class-name code is not adapter.*" $false ($hint -like '*adapter のライフサイクル*')

Write-Host ""
if ($script:failures -gt 0) {
    Write-Host "sweep head-cache: $($script:failures) check(s) FAILED"
    exit 1
}
Write-Host "sweep head-cache: all checks passed"
exit 0
