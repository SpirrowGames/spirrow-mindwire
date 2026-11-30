# Regression guard for the sweep's spawn-refused-before-start handling (deploy/run-conductor-scheduled.ps1).
#
# T-naysayer-attestation-preflight-counts-toward-stall, design v2.1 (Bohr msg-10329 v1 / msg-10331 v2 /
# msg-10333 v2.1, go Einstein). When mindwire-loop exits $SpawnRefusedBeforeStartExitCode (the run's
# first spawn was refused before anything of the role started) the wrapper must:
#   * revert the LAUNCH commit, so such runs never build launches_same_head up to STALLED;
#   * then take the generic non-zero path UNCHANGED: retry-pending on the first refusal, quarantine and
#     the Discord notice on the second (the retry is consumed — no $retryLaunched--), K counted;
#   * add one line to the quarantine notice saying no role was started.
# Design test list D-4'(b) items 7 (two exit-15 runs) and 8 (unknown code unchanged).
# Functions are lifted out of the sweep script's AST (dot-sourcing would run the sweep); the inline
# loop is pinned structurally on the AST, and the driver applies exactly the calls those checks pin.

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
                  'Register-CandidateFailure', 'Get-SpawnRefusedBeforeStartNote') {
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

# --- constant -----------------------------------------------------------------------------------------
$SpawnRefusedBeforeStartExitCode = [int](Get-ScriptValue '$SpawnRefusedBeforeStartExitCode')
Check 'SpawnRefusedBeforeStartExitCode is 15 (1-14 taken)' 15 $SpawnRefusedBeforeStartExitCode

# --- the notice line ------------------------------------------------------------------------------------
$row = @{ role = 'naysayer'; exc_type = 'NaysayerSdkSpawnRefusedError'; detail = 'preflight attestation failed' } | ConvertTo-Json -Compress
$out15 = @('Traceback (most recent call last):', "MINDWIRE_SPAWN_REFUSED_PAYLOAD $row")
$note = Get-SpawnRefusedBeforeStartNote -Output $out15
Check 'note says no role was started' $true ($note -like '*どの role も起動していません*')
Check 'note names the exception type' $true ($note -like '*NaysayerSdkSpawnRefusedError*')
Check 'note names the role' $true ($note -like '*role=naysayer*')
Check 'note says the run was not counted' $true ($note -like '*launches_same_head に数えていません*')
$noteBad = Get-SpawnRefusedBeforeStartNote -Output @('MINDWIRE_SPAWN_REFUSED_PAYLOAD {bad')
Check 'unreadable payload still yields the line (type unknown)' $true ($noteBad -like '*どの role も起動していません*spawn 前に拒否: unknown*')
$noteNone = Get-SpawnRefusedBeforeStartNote -Output @('no payload row at all')
Check 'missing payload still yields the line' $true ($noteNone -like '*spawn 前に拒否: unknown*')

# --- AST: where the branch sits and what it does --------------------------------------------------------
$loop = $ast.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $n.Variable.Extent.Text -eq '$cand' -and $n.Body.Extent.Text -match 'Invoke-HeadSkipCommitLaunch' }, $true) |
    Select-Object -First 1
Check 'sweep candidate loop found' $true ($null -ne $loop)
$body = $loop.Body.Extent.Text
$posInner = $body.IndexOf('& $inner')
$posReset = $body.IndexOf("`$spawnRefusedNote = ''")
$posBranch = $body.IndexOf('if ($code -eq $SpawnRefusedBeforeStartExitCode)')
$posNonZero = $body.IndexOf('if ($code -ne 0) {')
$posAppend = $body.IndexOf('if ($spawnRefusedNote) { $notificationBody += "`n$spawnRefusedNote" }')
$posSend = $body.IndexOf('-Key "__quarantine__/$($cand.key)"')
Check 'note is reset per candidate, before the branch' $true ($posReset -gt $posInner -and $posReset -lt $posBranch)
Check 'exit-15 branch precedes the generic non-zero branch' $true ($posBranch -gt $posInner -and $posBranch -lt $posNonZero)
Check 'quarantine notice appends the note before it is sent' $true ($posAppend -gt $posNonZero -and $posAppend -lt $posSend)

$branch = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -eq $SpawnRefusedBeforeStartExitCode' }, $true) | Select-Object -First 1
Check 'exit-15 branch found' $true ($null -ne $branch)
$bt = $branch.Clauses[0].Item2.Extent.Text
Check 'branch reverts the LAUNCH commit' $true ($bt -match 'Invoke-HeadSkipRevertLaunch -CommitOutput \$commitResult\.commit_output')
Check 'branch falls through (no continue)' $false ($bt -match '(?m)^\s*continue\s*$')
Check 'branch never breaks the tick' $false ($bt -match '(?m)^\s*break\s*$')
Check '7. branch does NOT give back the retry (retry is consumed)' $false ($bt -match '\$retryLaunched--')
Check 'branch leaves retry / quarantine to the generic path' $false ($bt -match 'Register-Candidate|New-RetryPendingRecord|New-QuarantineRecord|quarantineState|sweepFailures')
Check 'branch sets no disposition of its own (generic path says failed)' $false ($bt -match 'dispositions\[')
Check 'branch notifies nothing itself (the quarantine notice does)' $false ($bt -match 'Send-NotificationIfChanged')
$nonZero = $loop.Body.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -eq '$code -ne 0' -and $n.Clauses[0].Item2.Extent.Text -match "dispositions\[\`$cand\.key\] = 'failed'" }, $true) | Select-Object -First 1
Check 'generic branch found' $true ($null -ne $nonZero)
Check 'generic branch has no exit-15 exception' $false ($nonZero.Clauses[0].Item2.Extent.Text -match 'SpawnRefusedBeforeStart')

# --- driver: two exit-15 runs and one unknown code (items 7 and 8) --------------------------------------
# Mirrors the pinned order: exit-15 branch (revert) -> generic branch (Register-CandidateFailure).
$script:reverts = 0
$script:headSkip = @{ 'spirrow-mindwire/T-a' = 0 }   # launches_same_head as the LAUNCH commits leave it
function Invoke-Run {
    param([hashtable]$RetryState, [string]$Key, [int]$Code, $Output, [datetime]$Now)
    $script:headSkip[$Key]++                          # the LAUNCH commit made before spawn
    $spawnRefusedNote = ''
    if ($Code -eq $SpawnRefusedBeforeStartExitCode) {
        $script:reverts++
        $script:headSkip[$Key]--                      # Invoke-HeadSkipRevertLaunch
        $spawnRefusedNote = Get-SpawnRefusedBeforeStartNote -Output $Output
    }
    $rec = New-RetryPendingRecord -FirstFailureAt ($Now.ToString('o')) -ExitCode $Code -StopReason '' `
        -ErrorCode '' -FailureClass 'unknown' -FailureHead 'm9' -FailureControl 'run' -SessionLogPath 'x.log'
    $t = Register-CandidateFailure -RetryState $RetryState -Key $Key -Record $rec -Now $Now
    return @{ action = $t.action; note = $spawnRefusedNote }
}
$rs = @{ pending = @{}; events = @() }
$now = [datetime]::new(2026, 11, 30, 4, 0, 0, [DateTimeKind]::Utc)
$r1 = Invoke-Run -RetryState $rs -Key 'spirrow-mindwire/T-a' -Code 15 -Output $out15 -Now $now
Check '7. first exit 15 -> retry-scheduled' 'retry-scheduled' $r1.action
Check '7. first exit 15 leaves launches_same_head unchanged' 0 $script:headSkip['spirrow-mindwire/T-a']
Check '7. retry-pending is recorded (the retry is kept for the next tick)' $true ($rs.pending.ContainsKey('spirrow-mindwire/T-a'))
$r2 = Invoke-Run -RetryState $rs -Key 'spirrow-mindwire/T-a' -Code 15 -Output $out15 -Now $now.AddMinutes(10)
Check '7. second exit 15 -> quarantine' 'quarantine' $r2.action
Check '7. second exit 15 leaves launches_same_head unchanged' 0 $script:headSkip['spirrow-mindwire/T-a']
Check '7. both runs reverted their LAUNCH' 2 $script:reverts
Check '7. the quarantine notice carries the not-started line' $true ($r2.note -like '*どの role も起動していません*')
$script:reverts = 0
$rs8 = @{ pending = @{}; events = @() }
$script:headSkip['spirrow-mindwire/T-a'] = 0
$u1 = Invoke-Run -RetryState $rs8 -Key 'spirrow-mindwire/T-a' -Code 99 -Output @() -Now $now
$u2 = Invoke-Run -RetryState $rs8 -Key 'spirrow-mindwire/T-a' -Code 99 -Output @() -Now $now.AddMinutes(10)
Check '8. unknown code: retry then quarantine, as before' 'retry-scheduled/quarantine' "$($u1.action)/$($u2.action)"
Check '8. unknown code: LAUNCH not reverted (counted, as before)' 0 $script:reverts
Check '8. unknown code: launches_same_head counted twice' 2 $script:headSkip['spirrow-mindwire/T-a']
Check '8. unknown code: no not-started line' '' $u2.note

if ($script:failures -gt 0) { Write-Host "$($script:failures) check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
exit 0
