# Regression guard for T-digest-exceeds-discord-limit-and-is-dropped (msg-2099 through msg-2106).
#
# The failure this file's checks exist to prevent: msg-2013 §1 measured that 63 of the last 3 days'
# daily digests were rejected by Discord as HTTP 400 because the payload — a per-day listing of every
# human-parked and quarantined thread — passed the 2,000-char `content` limit. The dedup path in
# Send-NotificationIfChanged then marked those signatures as "notified", so the SAME alerts were
# suppressed 257 times after. Two-way failure: no digest AND no alert.
#
# The design (Bohr msg-2099 through msg-2106, endorsed by naysayer Einstein at msg-2100/2102/2104):
#   D-1  bounded renderer with fixed budget; +N 件 preserves total count when truncated
#   D-2  degraded fallback message on deterministic-payload (400/413) failure
#   D-3  alert path (Send-NotificationIfChanged) skips signature record on deterministic-payload;
#        transient (429/5xx/network) preserves the #138 R2 behavior of recording
#   D-5  status-code taxonomy: 400/413 → deterministic-payload, 401/403/404 → deterministic-permanent,
#        429/5xx/network → transient, unknown → transient (fail-safe)
#   D-6  notify-health carries only period-typed fields (last_full_success_period plus, since E-4,
#        first_attempt_period); ⚠ is a DERIVED predicate over period arithmetic, not a stored
#        counter (Einstein msg-2102: unstored state cannot be miscleared)
#   D-7  alert-path signature is semantic ("human:msg-2662") not payload-hash — regression-pinned so
#        a future refactor that rehashes the rendered body is caught (msg-2101)
#
# The full DoD list (msg-2106):
#   1  200-entry synthetic set renders within the shipped budget with correct total
#   2  400 forced → degraded delivered, retry within same period stops
#   3  401/403 forced → NO second POST, health recorded, alert-path NOT recorded
#   4  429 classified as transient (#138 R2 record preserved)
#   5  waiting set fixed, 3 periods advance → exactly 3 digests delivered (no suppression, no drift)
#   6  period boundary: 23:58 send → 00:03 tick does not double-send
#   7  400 forced 3 periods → exactly 3 degraded messages, last_full_success_period NOT advanced
#   8  conductor stopped 3 periods → first full delivery after recovery carries the ⚠
#   9  recovery → ⚠ disappears on the next period
#   10 provisional note declaring status-code taxonomy owner (D-5)
#   11 real-backlog run — deferred to live deploy (out of scope for this static test)
#
# DoDs 1, 5, 6, 7, 8, 9 are unit-testable against the lifted functions. DoDs 2, 3, 4, 10 are
# integration-scoped and are covered by direct helper checks. DoD 11 is a deploy-time acceptance.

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

# Tunables the lifted functions read from $script: scope. Set here so the lifted defaults resolve
# without pulling in the whole script (which would run it).
$script:QuarantineEscalatedAfter = [TimeSpan]::FromHours(24)
$script:QuarantineStaleAfter     = [TimeSpan]::FromDays(7)
$script:StarvedThreshold         = [TimeSpan]::FromHours(24)
$script:DailyDigestDeliveryTime  = [TimeSpan]::FromHours(9)

# $DigestBudget is READ FROM the script under test, never restated here (Einstein msg-2396 E-2,
# Bohr msg-2401 §3-1). The regression that motivates the parse is not "the number was wrong" but
# "this harness kept its own copy of the number": this line said 3500 and so did
# deploy/run-conductor-scheduled.ps1:102, so when production's value was wrong the suite could only
# prove the wrong value was self-consistent with itself. 1663 checks passed green on 2026-09-01 and
# 09-02 while every real digest was rejected 400. A literal here can drift from production; a parse
# cannot. Every budget assertion below compares against THIS value, and the one assertion that
# validates the value itself lives in the transport block further down.
$budgetAssignments = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq 'DigestBudget' }, $true)
if ($budgetAssignments.Count -ne 1) {
    throw "expected exactly one `$DigestBudget assignment in the sweep script, found $($budgetAssignments.Count)"
}
# The right-hand side must be a bare integer literal, and that is a REQUIREMENT rather than a
# convenience of the parser. This harness deliberately does not evaluate the expression: evaluating
# it would mean executing a fragment of the production script to learn the budget, which puts the
# harness back in the business of computing the number instead of reading the shipped one — the
# coupling E-2 removed. It would also let a budget that is only knowable at run time pass a suite
# whose entire purpose is that the shipped value is a fixed, inspectable number. Stated here
# because the bare `[int]` cast used to fail with a PowerShell conversion error that named neither
# the requirement nor this file (#215 gate round 2, msg-2424 weakest point; msg-2436 §4 residual).
# Failure direction is unchanged and safe either way — this cannot turn a red suite green.
$budgetLiteral = $budgetAssignments[0].Right.Extent.Text
if ($budgetLiteral -notmatch '^\d+$') {
    throw ("tests/Test-SweepDigest.ps1 requires `$DigestBudget to be assigned a bare integer " +
           "literal so the shipped budget can be read without executing the sweep script; found " +
           "'$budgetLiteral' in deploy/run-conductor-scheduled.ps1. Either restore a literal, or " +
           "change this harness deliberately — do not silently start evaluating the expression.")
}
$script:DigestBudget = [int]$budgetLiteral

# $DigestMaxParts is read from the script under test for the same reason as $DigestBudget, and is
# held to the same bare-integer-literal requirement.
$maxPartsAssign = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq 'DigestMaxParts' }, $true)
if ($maxPartsAssign.Count -ne 1) { throw "expected exactly one `$DigestMaxParts assignment, found $($maxPartsAssign.Count)" }
$maxPartsLiteral = $maxPartsAssign[0].Right.Extent.Text.Trim()
if ($maxPartsLiteral -notmatch '^\d+$') { throw "tests/Test-SweepDigest.ps1 requires `$DigestMaxParts to be a bare integer literal, got '$maxPartsLiteral'" }
$script:DigestMaxParts = [int]$maxPartsLiteral

# The N-3 token is READ FROM the script under test, for the same reason as $DigestBudget: a copy
# here could agree with itself while production's token drifted from the Python side's.
$n3TokenAssign = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq 'N3UnresolvedToken' }, $true)
if ($n3TokenAssign.Count -ne 1) { throw "expected exactly one `$N3UnresolvedToken assignment, found $($n3TokenAssign.Count)" }
$N3UnresolvedToken = $n3TokenAssign[0].Right.Extent.Text.Trim("'")

function Write-Log { param([string]$Message) }

$leaseLib = Join-Path $repoRoot 'deploy/lib/Lease.ps1'
if (-not (Test-Path -LiteralPath $leaseLib)) { throw "Lease lib not found: $leaseLib" }
. $leaseLib

$functions = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in 'New-QuarantineRecord', 'Get-DerivedQuarantineState', 'Get-FingerprintHint',
                  'Get-QuarantineReproHint',
                  'Format-DurationDigest', 'Get-ParkedRowTag', 'Get-StarvedKeys', 'New-DailyDigest',
                  'ConvertTo-UtcInstant',
                  'Test-DigestDelivered', 'Test-DigestFullSuccess',
                  'Get-DigestPeriod', 'Test-DigestDeliveryDue', 'Test-DailyDigestDue',
                  'Get-DigestPeriodsMissed', 'Get-DigestHealthWarning',
                  'New-DegradedDigestMessage', 'Get-NotificationFailureClass',
                  # For the PR-gate regression block below (alert-path spam-loop pin,
                  # degraded-fallback class-propagation pin).
                  'Test-NotificationSuppressed', 'Send-NotificationIfChanged',
                  'Resolve-DigestSendResult',
                  # T-next-line-carries-who-not-why Slice 3: the stop-reason line.
                  'Get-StopClassDigestLines',
                  # Slice 3b S3b-1: sweep.json `projects` and the declared-only park-wake scan.
                  'Get-SweepDeclaredProjects', 'Invoke-DeclaredProjectsParkWake', 'Test-HoldObserved',
                  # Test-HoldObserved's freshness gate (F2) calls these two.
                  'Test-HoldAckStale', 'ConvertFrom-ControlTimestamp',
                  # T-D8-codex-backend-adr14-15-amendment msg-6582 gap 1: the N-3 fail-safe line.
                  'Get-N3UnresolvedCount', 'Add-N3UnresolvedCount', 'Get-N3UnresolvedDigestLines',
                  # T-gate-fires-on-pr-open: 1c also scans clones no candidate names.
                  'Get-AutoGateProjects',
                  # T-daily-digest-over-discord-limit-drops-body: render on the whole body, send per message.
                  'Get-DigestContinuationHeader', 'Get-DigestFirstPartTail', 'Get-DigestCapLine',
                  'Get-DigestSplitGeometry', 'Get-DigestRenderBudget', 'Split-DigestMessage',
                  'New-DailyDigestParts', 'Invoke-DigestDelivery') {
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
function CheckTrue {
    param([string]$Name, [bool]$Actual, $Debug = $null)
    if ($Actual) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} — got '{1}'  debug={2}" -f $Name, $Actual, $Debug) }
}

# =============================================================================================
# D-5 / DoD 10 — status-code taxonomy is defined here PROVISIONALLY; owner is
# T-gate-review-submit-failure-handling. If that thread lands its own contract the mapping
# comes out and this test simply consults the shared helper (whatever its name ends up being).
# =============================================================================================
Write-Host "Get-NotificationFailureClass — provisional taxonomy pending T-gate-review-submit-failure-handling (D-5)"

Check "400 -> deterministic-payload (msg-2013's exact reproducer)" `
    'deterministic-payload' (Get-NotificationFailureClass -HttpStatus 400 -ExceptionMessage 'bad payload')
Check "413 -> deterministic-payload (some proxies rewrite oversize as 413)" `
    'deterministic-payload' (Get-NotificationFailureClass -HttpStatus 413 -ExceptionMessage 'payload too large')
Check "401 -> deterministic-permanent (bad token)" `
    'deterministic-permanent' (Get-NotificationFailureClass -HttpStatus 401 -ExceptionMessage 'unauthorized')
Check "403 -> deterministic-permanent (forbidden)" `
    'deterministic-permanent' (Get-NotificationFailureClass -HttpStatus 403 -ExceptionMessage 'forbidden')
Check "404 -> deterministic-permanent (webhook deleted)" `
    'deterministic-permanent' (Get-NotificationFailureClass -HttpStatus 404 -ExceptionMessage 'not found')
Check "429 -> transient (RATE-LIMITED, NOT deterministic — the whole point of the class)" `
    'transient' (Get-NotificationFailureClass -HttpStatus 429 -ExceptionMessage 'rate limited')
Check "500 -> transient" 'transient' (Get-NotificationFailureClass -HttpStatus 500 -ExceptionMessage 'server error')
Check "503 -> transient" 'transient' (Get-NotificationFailureClass -HttpStatus 503 -ExceptionMessage 'unavailable')
Check "0 (no status = network / DNS / proxy) -> transient" `
    'transient' (Get-NotificationFailureClass -HttpStatus 0 -ExceptionMessage 'no response')
# D-5 fail-safe: unknown 4xx defaults to transient. That is fail-safe because 4xx-transient is what
# the alert path was already doing before this thread (#138 R2), so behavior does not change under
# uncertainty; changing behavior under uncertainty is what msg-2013 §3(b) said was wrong.
Check "418 (I'm a teapot — unknown 4xx) -> transient (D-5 fail-safe)" `
    'transient' (Get-NotificationFailureClass -HttpStatus 418 -ExceptionMessage 'teapot')

# =============================================================================================
# D-6 / DoD 5, 6 — period gate is jitter-immune and drift-free by CONSTRUCTION.
# =============================================================================================
Write-Host ""
Write-Host "Get-DigestPeriod — a period id is the LOCAL calendar day (yyyy-MM-dd)"

$midday = [datetime]::Parse('2026-08-29T15:00:00Z')
# Local formatting: whatever the local zone is, a 12-hour spread within the same day should land
# on the SAME period id. This is the jitter immunity that replaces the fudge constant Einstein
# msg-2104 proposed — no 25h threshold, no 1.5-period ratio.
$local_2am = (Get-Date -Year 2026 -Month 8 -Day 29 -Hour 2 -Minute 0 -Second 0).ToUniversalTime()
$local_2pm = (Get-Date -Year 2026 -Month 8 -Day 29 -Hour 14 -Minute 0 -Second 0).ToUniversalTime()
$local_next2am = (Get-Date -Year 2026 -Month 8 -Day 30 -Hour 2 -Minute 0 -Second 0).ToUniversalTime()
Check "local 02:00 -> '2026-08-29'" '2026-08-29' (Get-DigestPeriod -Now $local_2am)
Check "local 14:00 same day -> SAME period id" '2026-08-29' (Get-DigestPeriod -Now $local_2pm)
Check "local 02:00 next day -> different period id" '2026-08-30' (Get-DigestPeriod -Now $local_next2am)

Write-Host "Test-DigestDeliveryDue — the second half of the two-part cadence gate"
$dt09 = [TimeSpan]::FromHours(9)
$local_08_59 = (Get-Date -Year 2026 -Month 8 -Day 29 -Hour 8 -Minute 59 -Second 0)
$local_09_00 = (Get-Date -Year 2026 -Month 8 -Day 29 -Hour 9 -Minute 0 -Second 0)
$local_09_05 = (Get-Date -Year 2026 -Month 8 -Day 29 -Hour 9 -Minute 5 -Second 0)
# The predicate is >=, so 09:00 EXACTLY delivers. An off-by-one that used > would silently defer
# every day's send by 5 minutes and eventually walk into evening on tick-heavy days.
Check "08:59 -> not due" $false (Test-DigestDeliveryDue -Now $local_08_59.ToUniversalTime() -DeliveryTime $dt09)
Check "09:00 exactly -> DUE" $true (Test-DigestDeliveryDue -Now $local_09_00.ToUniversalTime() -DeliveryTime $dt09)
Check "09:05 (jitter of a 5-min tick) -> due (jitter tolerance is 0 by construction, all 09:00-23:59 is due)" $true `
    (Test-DigestDeliveryDue -Now $local_09_05.ToUniversalTime() -DeliveryTime $dt09)

Write-Host "Test-DailyDigestDue - both halves, one definition (digest branch + liveness walk switch)"
$p0829 = Get-DigestPeriod -Now $local_09_05.ToUniversalTime()
Check "new period + delivery time reached -> due" $true `
    (Test-DailyDigestDue -DigestState @{ last_sent_period = '2026-08-28' } -Now $local_09_05.ToUniversalTime() -DeliveryTime $dt09)
Check "already sent this period -> not due" $false `
    (Test-DailyDigestDue -DigestState @{ last_sent_period = $p0829 } -Now $local_09_05.ToUniversalTime() -DeliveryTime $dt09)
Check "new period, before delivery time -> not due" $false `
    (Test-DailyDigestDue -DigestState @{ last_sent_period = '2026-08-28' } -Now $local_08_59.ToUniversalTime() -DeliveryTime $dt09)
Check "empty state (first run) after delivery time -> due" $true `
    (Test-DailyDigestDue -DigestState @{} -Now $local_09_05.ToUniversalTime() -DeliveryTime $dt09)

Write-Host "Get-DigestPeriodsMissed — period arithmetic, no stored counter (msg-2102 → msg-2103)"
Check "no history (initial state) -> 0 (do not alarm on first ever run)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null)
Check "same-day (unusual — a re-send within the period) -> 0" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-29')
Check "yesterday's success, today's tick -> 0 (healthy daily cadence)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-28')
Check "3 days ago last success -> 2 periods missed" `
    2 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-26')
Check "7 days ago last success -> 6 periods missed" `
    6 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-22')
# Malformed period ids should degrade to "no warning" rather than crashing — a bad state file
# must never take the sweep down. (The corrupt-state-does-not-fail-closed invariant.)
Check "malformed period id -> 0 (fail-open on unparseable input)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod 'garbage' -LastFullSuccessPeriod '2026-08-22')

# E-4 (Einstein msg-2396, accepted whole by Bohr msg-2401 §5) — "never succeeded" is NOT "first run".
#
# The measured failure: live state/notify-health.json carried last_error / last_error_class /
# last_attempt_at and no last_full_success_period at all, because that key is written only on a full
# success and there had not been one since #203 landed. The rule "no success record -> return 0"
# then read the total absence of success as a healthy first run, so the ⚠ stayed dark for exactly
# the state it exists to announce. A success record is an EDGE; "has never succeeded" is a LEVEL,
# and a level cannot be derived from an edge record alone. first_attempt_period supplies the
# missing lower bound: it says when the failing started, without any time-typed field entering the
# predicate (D-6 predicate discipline is preserved — every input here is a period id).
Check "never succeeded, first attempt is TODAY -> 0 (the attempt is still in flight)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null -FirstAttemptPeriod '2026-08-29')
Check "never succeeded, first attempt YESTERDAY -> 1 (yesterday's attempt failed and nobody was told)" `
    1 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null -FirstAttemptPeriod '2026-08-28')
Check "never succeeded since 2026-08-26 -> 3 (the live #203 regression shape)" `
    3 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null -FirstAttemptPeriod '2026-08-26')
# The two branches differ by one for the same delta, and that is the point: on the success branch
# the boundary period DELIVERED, on this branch it FAILED. Pinned side by side so a future
# "simplification" that collapses them has to argue with this line.
Check "same delta, success branch -> 0 while never-succeeded branch -> 1" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-28' -FirstAttemptPeriod '2026-08-28')
Check "a recorded success WINS over first_attempt_period (the stronger evidence)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod '2026-08-28' -FirstAttemptPeriod '2026-01-01')
Check "neither field -> 0 (genuinely nothing has been attempted yet)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null -FirstAttemptPeriod $null)
Check "malformed first_attempt_period -> 0 (corrupt state must not take the sweep down)" `
    0 (Get-DigestPeriodsMissed -CurrentPeriod '2026-08-29' -LastFullSuccessPeriod $null -FirstAttemptPeriod 'garbage')

# =============================================================================================
# D-6 / DoD 8, 9 — ⚠ derivation from period arithmetic
# =============================================================================================
Write-Host ""
Write-Host "Get-DigestHealthWarning — ⚠ is DERIVED from the period fields, not a stored flag"

$healthFresh = @{ last_full_success_period = '2026-08-28'; last_error_class = $null; last_attempt_at = '2026-08-29T09:00:00Z' }
$healthMissed3 = @{ last_full_success_period = '2026-08-26'; last_error_class = 'deterministic-payload'; last_attempt_at = '2026-08-29T09:00:00Z' }
$healthEmpty = @{}

$warnFresh = Get-DigestHealthWarning -Health $healthFresh -CurrentPeriod '2026-08-29'
CheckTrue "healthy state (yesterday's success) -> NO warning" ($null -eq $warnFresh) $warnFresh
$warnMissed = Get-DigestHealthWarning -Health $healthMissed3 -CurrentPeriod '2026-08-29'
CheckTrue "3-days-old success -> warning emitted" ($null -ne $warnMissed) $warnMissed
CheckTrue "warning mentions period count" ($warnMissed -match '2 期間') $warnMissed
CheckTrue "warning surfaces the last error class (diagnostic)" ($warnMissed -match 'deterministic-payload') $warnMissed
CheckTrue "warning shows the last success date" ($warnMissed -match '2026-08-26') $warnMissed
# DoD 5 & 9: on recovery from failure, next-period predicate must clear. Simulate: full success just
# landed at 2026-08-29, next tick is 2026-08-30 → 0 missed → no warning.
$healthRecovered = @{ last_full_success_period = '2026-08-29'; last_error_class = 'deterministic-payload'; last_attempt_at = '2026-08-29T09:00:00Z' }
$warnRecovered = Get-DigestHealthWarning -Health $healthRecovered -CurrentPeriod '2026-08-30'
CheckTrue "next period after recovery -> warning gone" ($null -eq $warnRecovered) $warnRecovered
# The empty-state case must be safe — no crash on first-ever run.
$warnEmpty = Get-DigestHealthWarning -Health $healthEmpty -CurrentPeriod '2026-08-29'
CheckTrue "empty health (first ever run) -> NO warning" ($null -eq $warnEmpty) $warnEmpty

# E-4 at the warning level. $healthNeverSucceeded is the LIVE shape measured on
# state/notify-health.json during the #203 regression, plus the first_attempt_period this change
# adds: three days of 400s and not one full delivery.
$healthNeverSucceeded = @{
    first_attempt_period = '2026-08-26'
    last_error_class = 'deterministic-payload'
    last_error = 'Response status code does not indicate success: 400 (Bad Request).'
    last_attempt_at = '2026-08-29T00:00:15.4356674Z'
}
$warnNever = Get-DigestHealthWarning -Health $healthNeverSucceeded -CurrentPeriod '2026-08-29'
CheckTrue "never-succeeded state -> warning emitted (the fail-open E-4 reported)" ($null -ne $warnNever) $warnNever
CheckTrue "never-succeeded warning says 一度も, not a fabricated last-success date" `
    ($warnNever -match '一度も') $warnNever
CheckTrue "never-succeeded warning counts the periods (3)" ($warnNever -match '3 期間') $warnNever
CheckTrue "never-succeeded warning names when the failing started" ($warnNever -match '2026-08-26') $warnNever
# The old wording interpolated an absent last-success into "（最後の成功 ）". Whatever the wording
# becomes, it must never render an empty date as though it were one.
CheckTrue "never-succeeded warning does NOT render an empty 最後の成功 field" `
    ($warnNever -notmatch '最後の成功\s*[）)]') $warnNever
# And the state that motivated the whole pin: first_attempt_period absent AND no success recorded
# is still treated as a first run, because in that state we genuinely cannot tell.
$warnUnknown = Get-DigestHealthWarning -Health @{ last_error_class = 'deterministic-payload' } -CurrentPeriod '2026-08-29'
CheckTrue "no period history at all -> still NO warning (nothing has been attempted)" ($null -eq $warnUnknown) $warnUnknown

# D-6 predicate discipline: the ⚠ predicate MUST NOT consult diagnostic fields. Verify by proving
# that a state whose diagnostic fields say "just failed" but whose period says "still healthy" does
# not emit a warning. This is the Einstein-msg-2102 §2 defect ("a transient recovery clears the
# counter") turned upside down: our version has no counter to clear.
$sneaky = @{
    last_full_success_period = '2026-08-28'   # healthy — 1 period ago
    last_error_class = 'deterministic-payload' # diagnostic says bad
    last_attempt_at = '2026-08-29T09:00:00Z'
    last_error = 'HTTP 400: bad request'
}
$warnSneaky = Get-DigestHealthWarning -Health $sneaky -CurrentPeriod '2026-08-29'
CheckTrue "predicate discipline: diagnostic 'failed' does NOT trip ⚠ when period is healthy" `
    ($null -eq $warnSneaky) $warnSneaky

# =============================================================================================
# D-2 — degraded fallback message shape
# =============================================================================================
Write-Host ""
Write-Host "New-DegradedDigestMessage — fixed-length, self-describing, safely below any limit"
$degraded_0 = New-DegradedDigestMessage -WaitingCount 0 -CurrentPeriod '2026-08-29'
$degraded_500 = New-DegradedDigestMessage -WaitingCount 500 -CurrentPeriod '2026-08-29'
CheckTrue "degraded message is well below the smallest Discord limit" ($degraded_500.Length -lt 500) $degraded_500.Length
CheckTrue "degraded message names the count so the operator knows queue size" ($degraded_500 -match '500') $degraded_500
CheckTrue "degraded message declares itself as a fallback (operator reads 'mechanism is broken, not the queue')" `
    ($degraded_500 -match '組み立てに失敗' -or $degraded_500 -match '失敗') $degraded_500
CheckTrue "degraded message carries the period id" ($degraded_500 -match '2026-08-29') $degraded_500
CheckTrue "degraded message directs the operator to chatroom (D-1: URL is auxiliary, direction is primary)" `
    ($degraded_500 -match 'chatroom') $degraded_500

# =============================================================================================
# E-2 (Einstein msg-2396 / Bohr msg-2401 §3) — the budget must be legal for the transport the
# digest actually ships on. This block is the one place that judges the VALUE of $DigestBudget;
# every other budget check in this file only asks "does the render fit the value we ship".
#
# What went wrong without it: the constant was chosen at 3,500 for `embed.description` (4,096),
# the transport move to embeds never happened, and the sender kept posting `content` (2,000). No
# check anywhere compared the budget to the limit of the transport in use, so the arithmetic error
# survived in a comment ("3,500 is well under the `content` 2,000 hard limit") and in the shipped
# constant, through a full PR-gate review, for four days of daily 400s.
# =============================================================================================
Write-Host ""
Write-Host "E-2 — shipped digest budget is legal for the transport the sender actually uses"

$sweepText = Get-Content -Raw -LiteralPath $sweepScript

# Discord's hard limit for a single message's `content` field.
$DiscordContentHardLimit = 2000

CheckTrue "the sender posts the digest as Discord ``content`` (the field whose limit is $DiscordContentHardLimit)" `
    ($sweepText -match '@\{\s*content\s*=\s*\$Message\s*\}') 'Send-Notification payload shape'
CheckTrue "shipped `$DigestBudget ($($script:DigestBudget)) is within the ``content`` hard limit ($DiscordContentHardLimit)" `
    ($script:DigestBudget -le $DiscordContentHardLimit) $script:DigestBudget
# Both Discord budgets in the wrapper answer to the same limit. Pinned together so raising one
# without the other is visible: they were 3500 and 1950 for the same 2,000-char field.
$decisionBudgetAssignments = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq 'DecisionMessageDiscordBudget' }, $true)
# Same integer-literal requirement as $DigestBudget above, and folded into the boolean rather than
# left to the cast: an expression here used to abort the whole suite with a conversion error that
# named nothing. Now it fails this one named check instead.
$decisionBudgetLiteral = if ($decisionBudgetAssignments.Count -eq 1) { $decisionBudgetAssignments[0].Right.Extent.Text } else { $null }
CheckTrue "`$DecisionMessageDiscordBudget is also within the ``content`` hard limit" `
    ($decisionBudgetLiteral -match '^\d+$' -and [int]$decisionBudgetLiteral -le $DiscordContentHardLimit) `
    $(if ($null -ne $decisionBudgetLiteral) { $decisionBudgetLiteral } else { "assignments=$($decisionBudgetAssignments.Count)" })

# E-4's field needs a WRITER, not just a reader. This thread has now shipped three fields whose
# consumer existed while nothing supplied a value (`next_participant`, `last_full_success_period`,
# and the quarantine error class — Bohr msg-2401 §5 E-6 counts them). A reader-only field reads as
# "healthy" forever, which is the precise shape of the fail-open E-4 reports.
CheckTrue "``first_attempt_period`` has exactly one writer in the sweep script" `
    (([regex]::Matches($sweepText, "\`$notifyHealth\['first_attempt_period'\]\s*=")).Count -eq 1) `
    ([regex]::Matches($sweepText, "\`$notifyHealth\['first_attempt_period'\]\s*=")).Count

# =============================================================================================
# D-1 / DoD 1 — bounded renderer under a large synthetic waiting set stays ≤ budget with correct totals
# =============================================================================================
Write-Host ""
Write-Host "New-DailyDigest -Budget — 200-entry synthetic waiting set stays under the shipped budget with correct total (DoD 1)"

$now = [datetime]::Parse('2026-08-29T15:00:00Z').ToUniversalTime()

# Build a 200-entry synthetic quarantine map with 50-char ids similar to the real world sample
# msg-2013 §1 quoted ("spirrow-voxelworld/T-materializechunk-zone-relocation-crash" — 55 chars).
$bigQ = @{}
for ($i = 0; $i -lt 200; $i++) {
    $key = "spirrow-voxelworld/T-synthetic-entry-{0:D3}-crash-loop" -f $i
    $bigQ[$key] = @{
        state = 'quarantined'
        first_failure_at = $now.AddHours(-1 - $i).ToString('o')
        failure_fingerprint = @{ head = "msg-$i"; control = 'run' }
    }
}

$digest = New-DailyDigest -QuarantineState $bigQ -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -Budget $script:DigestBudget

CheckTrue "200-entry digest fits within the shipped budget (≤ $($script:DigestBudget) chars)" ($digest.Length -le $script:DigestBudget) $digest.Length
CheckTrue "digest carries the correct total (200, NOT the truncated count)" ($digest -match '隔離中: 200 件') $digest.Substring(0, [Math]::Min(300, $digest.Length))
CheckTrue "digest emits the +N 件 marker so the reader knows something was omitted" ($digest -match '\+\d+ 件（省略）') $digest
CheckTrue "oldest entry is present (age-descending sort → oldest survives truncation)" `
    ($digest -match 'T-synthetic-entry-199-crash-loop') $digest
CheckTrue "newest entry is omitted (dropped first because it is least likely to be forgotten)" `
    ($digest -notmatch 'T-synthetic-entry-000-crash-loop') $digest

Write-Host "New-DailyDigest -Budget — human-parked section respects the same budget contract"
# The 判断待ち section is what msg-2013 said drove the 400s ("human-parked 14 + 隔離 4"). Verify a
# large human-parked list truncates correctly and shows the total. 50 entries with realistic keys.
$bigParked = @()
for ($i = 0; $i -lt 50; $i++) {
    $bigParked += [PSCustomObject]@{
        key = ("spirrow-voxelworld/T-parked-thread-{0:D2}-decision-pending" -f $i)
        project = 'spirrow-voxelworld'
        thread_id = ("T-parked-thread-{0:D2}-decision-pending" -f $i)
        head_msg_id = "msg-$i"
    }
}
$digest2 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -HumanParked $bigParked -Budget $script:DigestBudget
CheckTrue "50-entry parked digest fits within budget" ($digest2.Length -le $script:DigestBudget) $digest2.Length
CheckTrue "digest carries the correct human-parked total" ($digest2 -match '判断待ち: 50 件') $digest2.Substring(0, [Math]::Min(300, $digest2.Length))

Write-Host "New-DailyDigest -Budget = 0 — legacy callers (unbounded) still work"
$digest3 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @()
CheckTrue "unbounded call still renders (existing tests pass, but pin it explicitly here too)" `
    ($digest3.Length -gt 0) $digest3.Length
CheckTrue "unbounded call does NOT contain +N marker (no truncation)" ($digest3 -notmatch '\+\d+ 件（省略）') $digest3

Write-Host "New-DailyDigest -SummonLines — the Summon lines are the first lines, above the ⚠ line (T-human-call-priority-interrupt PR-3)"
$summonTop = @('ヒューマンコール中: S (A)、巻き添えで 2 本停止中、経過 3 時間', '⚠ Q の HOLD の原因: owner プロジェクト M、active_summon の形が壊れている (Q 自身の設定ではない)')
$digestS = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -Budget $script:DigestBudget -HealthWarning '⚠ test-health' -SummonLines $summonTop
$digestSLines = @($digestS -split "`n")
CheckTrue "line 1 and 2 are the Summon lines, in order" ($digestSLines[0] -ceq $summonTop[0] -and $digestSLines[1] -ceq $summonTop[1]) ($digestSLines[0..3] -join ' | ')
CheckTrue "the ⚠ line follows them, then the header" ($digestSLines[2] -ceq '⚠ test-health' -and $digestSLines[3] -like 'MindWire 日次ダイジェスト*') ($digestSLines[0..3] -join ' | ')
CheckTrue "with Summon lines the digest still fits the budget" ($digestS.Length -le $script:DigestBudget) $digestS.Length
$digestNoS = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() -SummonLines @()
CheckTrue "no Summon lines leave the digest exactly as it was" ($digestNoS -ceq $digest3) ''

# =============================================================================================
# F-1 — PER-SECTION ROW FLOOR (Bohr msg-2418 §4-4, rescoped by msg-2436 §4)
#
# The defect these cases exist to prevent: the renderer's trailing reserve counted the HEADERS of
# the later sections and none of their ROWS, so the first row-emitting section was allowed to eat
# the budget and every later section printed a correct header, a correct count, and nothing else.
# Measured in production, not derived — the 2026-09-03 10:50 delivery (1735 chars, the first full
# digest since 08-30) carried 4 of 21 判断待ち rows and 1 of 3 飢餓 rows; on 09-02, with 12
# quarantine entries instead of 3, the same renderer carried 0 of 21 判断待ち rows. The visible row
# count was a decreasing function of the PRECEDING sections' load.
#
# WHAT IS AND IS NOT ASSERTED HERE (msg-2418 §4-3 / msg-2436 §4, explicit prohibition): the 4 / 1 /
# 0 figures above are the pre-fix measurements that make these cases negative controls. They are
# NOT expected values and must never be written as assertions — pinning the defect as the spec is
# the exact failure the whole thread is closing. What is asserted is the invariant: every non-empty
# row-emitting section emits at least one row, and the total still fits the shipped budget.
# =============================================================================================
Write-Host ""
Write-Host "F-1 — every non-empty row section keeps a floor of one row (msg-2436 §4)"

# Row counter. Walks the rendered digest and attributes each line to the section it belongs to,
# skipping the lines that are not rows: sub-headers, (該当なし), overflow markers, the 取得失敗
# count line, and the indented repro-hint continuation that T-sdk-is-error-loses-the-reason S-8
# attaches to a quarantine row (it is part of the row above it, not a row of its own).
function Get-DigestRowCounts {
    param([string]$Digest)
    $counts = @{ quarantine = 0; parked = 0; fetcherr = 0; mergewait = 0; stalehuman = 0; starved = 0; launchwait = 0 }
    $sec = $null
    foreach ($l in ($Digest -split "`n")) {
        if ($l -match '^隔離中: ')       { $sec = 'quarantine'; continue }
        if ($l -match '^判断待ち: ')     { $sec = 'parked'; continue }
        if ($l -match '^\s+取得失敗: ')  { $sec = 'fetcherr'; continue }
        # DECIDED 2e-1c: merge waits have their own section after 取得失敗; they are not 判断待ち rows.
        if ($l -match '^merge 待ち（')   { $sec = 'mergewait'; continue }
        # msg-5889 D-1: the 停止中 section sits between 取得失敗 and 飢餓.
        if ($l -match '^停止中（')        { $sec = 'stalehuman'; continue }
        if ($l -match '^飢餓 ')           { $sec = 'starved'; continue }
        # T-sweep-starves-deep-candidates: the section after 飢餓. Its rows are not 飢餓 rows.
        if ($l -match '^起動待ち飢餓 ')   { $sec = 'launchwait'; continue }
        if ($l -match '^\(0 件でも')      { $sec = $null; continue }
        if ($null -eq $sec -or $l -eq '') { continue }
        if ($l -match '^\s+\+\d+ 件（省略') { continue }
        if ($l -match '^\s+\[(stale|escalated|quarantined)\]') { continue }
        if ($l -match '^\s+\(該当なし\)') { continue }
        if ($sec -ne 'fetcherr' -and $l -match '^\s{4}\S') { continue }
        $counts[$sec] = $counts[$sec] + 1
    }
    return $counts
}

# Shared fixture pieces. Key and question widths are taken from the real 2026-09-03 population so
# the rows compete for the budget the way production's rows do; a fixture with short rows cannot
# reproduce a defect whose whole mechanism is row width.
$f1Now = [datetime]::Parse('2026-09-03T01:50:13Z').ToUniversalTime()
$f1ParkedKeys = @(
    'spirrow-magickit/T-dashboard-panels-do-not-name-the-project'
    'spirrow-magickit/T-decision-page'
    'spirrow-magickit/T-decision-post-error-rerender-mode'
    'spirrow-mindwire/T-gate-bootstrap-close-refused-and-tick-crash'
    'spirrow-mindwire/T-gate-reads-stale-base-diff'
    'spirrow-mindwire/T-gate-silently-suppresses-approve-on-truncated-diff'
    'spirrow-mindwire/T-infra-failure-posts-empty-rc'
    'spirrow-mindwire/T-naysayer-blocking-bar-undefined'
    'spirrow-mindwire/T-role-null-must-become-impossible'
    'spirrow-mindwire/T-error-envelope-read-as-data'
    'spirrow-mindwire/T-verdict-echo-after-real-verdict'
    'spirrow-mindwire/T-denial-detail-and-overdeny'
    'spirrow-mindwire/T-per-project-deploy-rule'
    'spirrow-mindwire/T-adr-index-dangling-references'
    'spirrow-mindwire/T-design-spec-delivery'
    'spirrow-mindwire/T-sdk-is-error-loses-the-reason'
    'spirrow-mindwire/T-exclusive-resource-lease-queue'
    'spirrow-verimend/T-verimend-scaffold'
    'spirrow-voxelworld/T-lod0-sliver-shards'
    'spirrow-voxelworld/T-materializechunk-zone-relocation-crash'
    'spirrow-voxelworld/T-ephemeral-develop-pr-retarget'
)
# The composer's question is flattened and capped at 80 chars by the renderer, so an 80-char filler
# reproduces the shipped row width exactly without carrying 21 real questions into this file.
$f1Question = 'This thread is waiting on a human decision and the composed question runs long en'
$f1Parked = @()
$f1Pending = @{}
for ($i = 0; $i -lt $f1ParkedKeys.Count; $i++) {
    $k = $f1ParkedKeys[$i]
    $head = "msg-{0}" -f (2300 + $i)
    $f1Parked += [PSCustomObject]@{
        key = $k; project = ($k -split '/', 2)[0]; thread_id = ($k -split '/', 2)[1]; head_msg_id = $head
    }
    $f1Pending[$k] = [PSCustomObject]@{
        signature = "human:$head"
        envelope  = [PSCustomObject]@{ composer_status = 'ok'; output = [PSCustomObject]@{ question = $f1Question } }
    }
}

# Quarantine records carry BOTH a fingerprint and a session_log_path, so each row gains the S-8
# repro-hint continuation line — ~150 chars per entry, and the reason the quarantine section can
# swallow the budget with only a handful of entries.
function New-F1QuarantineSet {
    param([int]$Count, [datetime]$Now)
    $q = @{}
    for ($i = 0; $i -lt $Count; $i++) {
        $q["spirrow-mindwire/T-quarantined-thread-{0:D2}-conductor-failure" -f $i] = @{
            state               = 'quarantined'
            first_failure_at    = $Now.AddHours(-25 - $i).ToString('o')
            failure_fingerprint = @{ head = "msg-{0}" -f (1700 + $i); control = 'run' }
            session_log_path    = 'C:\Users\tomtar\spirrow-mindwire-data\logs\conductor-2026-09-02.log'
        }
    }
    return $q
}

# Starvation is driven off $LiveKeys + $EvaluatedState, so the fixture supplies stale evaluation
# timestamps rather than a starved list.
function New-F1StarvedState {
    param([int]$Count, [datetime]$Now)
    $keys = @(
        'spirrow-voxelworld/T-ephemeral-develop-pr-retarget'
        'spirrow-mindwire/T-rider3-objection-parser-injection-surface'
        'spirrow-mindwire/T-stalled-pr-has-no-detector'
        'spirrow-mindwire/T-spec-pin-hardening-and-id-audit'
        'spirrow-mindwire/T-implementer-context-drop-unexplained'
    )
    $state = @{}
    for ($i = 0; $i -lt $Count; $i++) {
        $state[$keys[$i]] = @{ last_evaluated_at = $Now.AddHours(-25 - ($i * 5)).ToString('o') }
    }
    return $state
}

function Test-F1Floor {
    param([string]$CaseName, [string]$Digest, [hashtable]$NonEmptySections)
    CheckTrue "$CaseName — total still fits the shipped budget (≤ $($script:DigestBudget))" `
        ($Digest.Length -le $script:DigestBudget) $Digest.Length
    $rows = Get-DigestRowCounts -Digest $Digest
    foreach ($sec in $NonEmptySections.Keys) {
        CheckTrue "$CaseName — 「$($NonEmptySections[$sec])」 section emits at least one row (floor)" `
            ($rows[$sec] -ge 1) "rows=$($rows[$sec]) of section '$sec'; digest=$Digest"
    }
}

# --- Case (i): a heavier synthetic load over the 2026-09-03 quarantine/parked shape ------------
# 隔離 3 (with repro-hint continuations) / 判断待ち 21 (enriched) / 飢餓 5 / 取得失敗 0. The 飢餓 5 is
# SYNTHETIC and deliberately heavier than production: the digest actually delivered at 10:50 that
# day carried 飢餓 3, not 5 (conductor log line 9040, "sending daily digest (3 quarantined, 3
# starved, 21 human-parked, payload=1735 chars)"; the 10:50 in the rendered header is $nowUtc,
# fixed at tick start, while the send is logged at 11:25). 飢餓 5 is kept because it is a strictly
# harder budget case and moves neither verdict. L418 above states the delivered figures.
# Pre-fix measurements (negative controls, NOT expectations), each named with the run that produced
# it — this fixture (隔離 3 / 判断待ち 21 / 飢餓 5) against the renderer at 97ffd89: 判断待ち 4 rows,
# 飢餓 1 row, 1692 of 1950 chars used. The delivered shape (隔離 3 / 判断待ち 21 / 飢餓 3) against
# that same renderer: 判断待ち 4 rows, 飢餓 1 row, 1682 of 1950 chars used. 飢餓 renders 1 row at
# both loads, so the earlier "飢餓 2 rows" here belonged to no run at all.
$f1aStarvedState = New-F1StarvedState -Count 5 -Now $f1Now
$f1aDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 3 -Now $f1Now) `
    -EvaluatedState $f1aStarvedState -HeadsByProject @{} -ControlByProject @{} -Now $f1Now `
    -LiveKeys @($f1aStarvedState.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors @() -Budget $script:DigestBudget
CheckTrue "case (i) renders the intended load (隔離 3 / 判断待ち 21 / 飢餓 5, 飢餓 synthetic)" `
    (($f1aDigest -match '隔離中: 3 件') -and ($f1aDigest -match '判断待ち: 21 件') -and `
     ($f1aDigest -match '飢餓 \(24h 以上評価されていない\): 5 件')) $f1aDigest
Test-F1Floor -CaseName 'case (i) 2026-09-03 shape with 飢餓 raised to 5' -Digest $f1aDigest `
    -NonEmptySections @{ quarantine = '隔離中'; parked = '判断待ち'; starved = '飢餓' }

# --- Case (ii): the saturated 2026-09-02 shape --------------------------------------------------
# 隔離 12 / 判断待ち 21. Pre-fix measurement (negative control, NOT an expectation): 判断待ち 0 rows
# — the live reading Heisenberg took at msg-2409, where the section printed its header, its true
# count of 21, and a bare "+21 件（省略）".
$f1bStarvedState = New-F1StarvedState -Count 1 -Now $f1Now
$f1bDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 12 -Now $f1Now) `
    -EvaluatedState $f1bStarvedState -HeadsByProject @{} -ControlByProject @{} -Now $f1Now `
    -LiveKeys @($f1bStarvedState.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors @() -Budget $script:DigestBudget
CheckTrue "case (ii) reproduces the saturated shape (隔離 12 / 判断待ち 21)" `
    (($f1bDigest -match '隔離中: 12 件') -and ($f1bDigest -match '判断待ち: 21 件')) $f1bDigest
Test-F1Floor -CaseName 'case (ii) 2026-09-02 saturated shape' -Digest $f1bDigest `
    -NonEmptySections @{ quarantine = '隔離中'; parked = '判断待ち'; starved = '飢餓' }

# --- All four row-emitting surfaces競合 at once (msg-2418 §4-2) ---------------------------------
# Until F-1 the suite had no budget case in which two row-emitting sections competed at all: the
# 200-entry check renders quarantine only, the 50-parked check renders 判断待ち only, and the
# 100-error check renders fetch errors only. A shared budget cannot be verified by tests that never
# make its claimants compete.
$f1cErrors = @()
for ($i = 0; $i -lt 8; $i++) {
    $f1cErrors += [PSCustomObject]@{
        thread_id = ("spirrow-voxelworld/T-parked-{0:D3}-fetch-error-with-long-detail" -f $i)
        reason    = 'HTTP 503 upstream server temporarily unavailable — retrying next tick'
    }
}
$f1cStarvedState = New-F1StarvedState -Count 5 -Now $f1Now
$f1cDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 12 -Now $f1Now) `
    -EvaluatedState $f1cStarvedState -HeadsByProject @{} -ControlByProject @{} -Now $f1Now `
    -LiveKeys @($f1cStarvedState.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors $f1cErrors -Budget $script:DigestBudget
Test-F1Floor -CaseName 'all four row sections competing' -Digest $f1cDigest `
    -NonEmptySections @{ quarantine = '隔離中'; parked = '判断待ち'; fetcherr = '取得失敗'; starved = '飢餓' }

# --- The exception clause, said out loud (msg-2436 §4 item 4) ----------------------------------
# When even one row per section does not fit, the floor cannot be honoured. The renderer must not
# quietly print zero rows: the section says the omission was caused by the budget.
$f1dStarvedState = New-F1StarvedState -Count 5 -Now $f1Now
$f1dDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 12 -Now $f1Now) `
    -EvaluatedState $f1dStarvedState -HeadsByProject @{} -ControlByProject @{} -Now $f1Now `
    -LiveKeys @($f1dStarvedState.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors @() -Budget 700
CheckTrue "starved budget — total still fits (upper bound holds under the floor rule)" `
    ($f1dDigest.Length -le 700) $f1dDigest.Length
CheckTrue "starved budget — a section that could not seat even one row SAYS the budget caused it" `
    ($f1dDigest -match '\+\d+ 件（省略 — 予算不足で 0 行）') $f1dDigest

# --- A dropped row must have been genuinely unaffordable (msg-2436 §4 item 2) ------------------
# The floor is only half of F-1. The other half is that the reserve which starves a section must
# not itself be dead weight. Two SEPARATE runs measure that, kept apart here because this comment
# previously merged them into one figure that belonged to neither run (msg-2447 §6):
#   * the delivered 2026-09-03 shape (隔離 3 / 判断待ち 21 / 飢餓 3) against the renderer at 97ffd89
#     dropped 17 of 21 判断待ち rows and 2 of 3 飢餓 rows, leaving 268 of 1950 characters unspent;
#   * the uniform-row fixture built just below (隔離 2 / 判断待ち 21 / 飢餓 20) against that same
#     renderer leaves 220 of 1950 unspent — the figure this very check prints when it is red
#     ("len=1730 rowCost=52 budget=1950 unspent=220"), dropping 16 判断待ち and 16 飢餓 rows.
# Both have one cause: $trailingReserve = 400 was an estimate of trailing content that had already
# been emitted, so the reserve outlived the content it stood for. 飢餓 is the last row-emitting
# section — only the footer follows it — so if it reports an omission, the budget must actually be
# spent. Uniform-width rows here so the width of the row that was dropped is known exactly (all
# keys are the same length and all ages fall in the same formatting bucket).
$f1eNow = $f1Now
$f1eState = @{}
for ($i = 0; $i -lt 20; $i++) {
    $f1eState["spirrow-mindwire/T-starved-uniform-row-{0:D2}" -f $i] = @{
        last_evaluated_at = $f1eNow.AddHours(-30).ToString('o')
    }
}
$f1eDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 2 -Now $f1eNow) `
    -EvaluatedState $f1eState -HeadsByProject @{} -ControlByProject @{} -Now $f1eNow `
    -LiveKeys @($f1eState.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors @() -Budget $script:DigestBudget
$f1eRows = @(($f1eDigest -split "`n") | Where-Object { $_ -match '^  spirrow-mindwire/T-starved-uniform-row-\d\d\s' })
$f1eWidths = @($f1eRows | ForEach-Object { $_.Length } | Sort-Object -Unique)
CheckTrue "slack case — 飢餓 truncated and its rows are uniform width (fixture precondition)" `
    (($f1eDigest -match '飢餓 \(24h 以上評価されていない\): 20 件') -and $f1eRows.Count -ge 1 -and `
     $f1eRows.Count -lt 20 -and $f1eWidths.Count -eq 1) `
    "emitted=$($f1eRows.Count) distinctWidths=$($f1eWidths -join ',')"
CheckTrue "slack case — the dropped 飢餓 row genuinely did not fit (no dead reserve behind it)" `
    (($f1eDigest.Length + 1 + $f1eWidths[0]) -gt $script:DigestBudget) `
    "len=$($f1eDigest.Length) rowCost=$(1 + $f1eWidths[0]) budget=$($script:DigestBudget) unspent=$($script:DigestBudget - $f1eDigest.Length)"

# --- The retired constants stay retired (msg-2436 §4 item 2) -----------------------------------
# $trailingReserve = 400 and the inline 250 were estimates of the trailing content. F-1 replaced
# them with a computation over the real lists. Re-adding either as a constant would recreate the
# double bookkeeping — a number that has to be kept in step with content it cannot see — which is
# the same failure mode E-2 closed when the harness held its own copy of $DigestBudget.
foreach ($retired in 'trailingReserve', 'overflowMarker') {
    $stillAssigned = $ast.FindAll({ param($n)
        $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
        $n.Left.VariablePath.UserPath -eq $retired }, $true)
    CheckTrue "`$$retired stays retired (reserve is computed at render time, not estimated)" `
        ($stillAssigned.Count -eq 0) $stillAssigned.Count
}

# =============================================================================================
# D-6 / D-1 — ⚠ line prepends above the header when passed
# =============================================================================================
Write-Host ""
Write-Host "New-DailyDigest -HealthWarning — ⚠ line goes ABOVE the header (mobile preview)"

$warned = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -HealthWarning "⚠ フル digest が 2 期間配送できていません（最後の成功 2026-08-27）"
CheckTrue "⚠ line appears in the digest" ($warned -match '⚠') $warned
CheckTrue "⚠ line is on the FIRST line (before the MindWire header)" `
    ($warned.Split("`n")[0] -match '⚠') $warned.Split("`n")[0]

$noWarning = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -HealthWarning $null
CheckTrue "null health warning -> no ⚠ line" ($noWarning -notmatch '⚠ フル digest') $noWarning
# Existing content-tests continue to pass — the digest structure below the ⚠ is unchanged.
CheckTrue "MindWire header still present" ($noWarning -match 'MindWire 日次ダイジェスト') $noWarning

# =============================================================================================
# D-1 — summary line drives action from line 1 (msg-2099: "1 行目で行動が決まる")
# =============================================================================================
Write-Host ""
Write-Host "New-DailyDigest — summary line names counts and oldest age (msg-2099 D-1)"

$q_summary = @{}
$q_summary['p/T-old-1'] = @{ state='quarantined'; first_failure_at = $now.AddDays(-6).ToString('o');
                             failure_fingerprint = @{ head='msg-1'; control='run' } }
$q_summary['p/T-recent-1'] = @{ state='quarantined'; first_failure_at = $now.AddHours(-2).ToString('o');
                                failure_fingerprint = @{ head='msg-2'; control='run' } }
$parked_summary = @(
    [PSCustomObject]@{ key='p/T-parked-1'; project='p'; thread_id='T-parked-1'; head_msg_id='msg-p1' }
    [PSCustomObject]@{ key='p/T-parked-2'; project='p'; thread_id='T-parked-2'; head_msg_id='msg-p2' }
)
$digest_summary = New-DailyDigest -QuarantineState $q_summary -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now `
    -LiveKeys @('p/T-old-1','p/T-recent-1') -HumanParked $parked_summary
CheckTrue "summary line names human-parked count" ($digest_summary -match 'human-parked 2') $digest_summary
CheckTrue "summary line names 隔離 count" ($digest_summary -match '隔離 2') $digest_summary
CheckTrue "summary line names 最古 (oldest waiting days) — 6d matches the T-old-1 age" `
    ($digest_summary -match '最古 6d') $digest_summary

# =============================================================================================
# PR-GATE REGRESSION BLOCK — 2026-08-30 naysayer review of PR #203 found two spam loops in the
# first revision. Both are pinned here so a future edit that reintroduces them fails loudly.
# =============================================================================================
Write-Host ""
Write-Host "PR-gate regression (2026-08-30): the two spam loops must stay closed"

# --- Spam loop #1: alert-path deterministic-payload retry loop ---------------------------------
# Reproducer: a systemic alert with signature S fires; Send-Notification returns 400. If
# Send-NotificationIfChanged SKIPS recording the signature (as the first PR revision did), the
# next 5-minute tick generates the same alert with the same S, dedup check passes (nothing
# recorded), sends again, 400 again — forever. THE fix is: record on every outcome. The dedup map
# is keyed by $Key (thread id), NOT by $Signature: a DIFFERENT signature for the same key
# already bypasses the check because `$State[$Key] -eq $Signature` is false when signatures
# differ, so recording the failed signature never blocks a new-signature alert.
$state = @{}
$key = 'p/T-spam-loop'
$sig1 = 'human:msg-A'
$script:sentMessages = @()
# Stub Send-Notification to return the 400/payload class the first PR revision was skipping on.
function global:Send-Notification { param([string]$Message) $script:sentMessages += $Message; return @{ status='failed'; class='deterministic-payload'; http_status=400; error='bad' } }
Send-NotificationIfChanged -State $state -Key $key -Signature $sig1 -Message 'alert body #1'
$countAfterFirstFailure = $script:sentMessages.Count
Send-NotificationIfChanged -State $state -Key $key -Signature $sig1 -Message 'alert body #2 (identical sig)'
$countAfterSecondCall = $script:sentMessages.Count
Check "spam-loop #1: SAME signature after 400 -> suppressed on 2nd call (no 2nd POST)" `
    $countAfterFirstFailure $countAfterSecondCall
CheckTrue "spam-loop #1: state was recorded so Test-NotificationSuppressed returns true" `
    (Test-NotificationSuppressed -State $state -Key $key -Signature $sig1)
# DIFFERENT signature for the SAME key still tries — this is what recording the failed signature
# preserves (contra the first PR revision's rationale that skipping was needed to unblock new sigs).
$sig2 = 'human:msg-B'
Send-NotificationIfChanged -State $state -Key $key -Signature $sig2 -Message 'alert body #3 (new sig)'
Check "spam-loop #1: DIFFERENT signature for same key still POSTs (new-sig delivery preserved)" `
    ($countAfterSecondCall + 1) $script:sentMessages.Count
Remove-Item Function:\Send-Notification -ErrorAction SilentlyContinue

# --- Spam loop #2: digest-path deterministic-permanent 404 loop --------------------------------
# Reproducer: the webhook was deleted from Discord side. Send-Notification returns
# {status=failed, class=deterministic-permanent, http_status=404}. If Test-DigestDelivered
# inspects ONLY $status (as the first PR revision did), it returns false → last_sent_period is
# NOT advanced → next 5-min tick sees "digest due", POSTs again, 404 again — forever, for the
# rest of the day. THE fix: Test-DigestDelivered inspects $class too, and returns true for any
# non-retryable failure class (permanent OR payload-after-degraded-also-failed).
Check "spam-loop #2: failed(deterministic-permanent) advances cadence (no 404 spam)" $true `
    (Test-DigestDelivered -Result @{ status='failed'; class='deterministic-permanent'; http_status=404 })
Check "spam-loop #2: failed(deterministic-payload, both attempts failed) advances cadence" $true `
    (Test-DigestDelivered -Result @{ status='failed'; class='deterministic-payload'; http_status=400 })
# And the necessary complement: transient IS held (retry next tick), or the cadence gate loses
# its whole reason to exist.
Check "spam-loop #2 complement: failed(transient) HOLDS cadence (retry next tick)" $false `
    (Test-DigestDelivered -Result @{ status='failed'; class='transient'; http_status=503 })

# =============================================================================================
# PR-GATE REGRESSION BLOCK (round 3) — 2026-08-30 review of PR #203 found two more issues.
# =============================================================================================
Write-Host ""
Write-Host "PR-gate regression (2026-08-30, round 3): degraded-fallback class propagation"

# --- Round 3, item 1: degraded-fallback class propagation --------------------------------------
# Reproducer: the FULL digest 400s (deterministic-payload); the degraded fallback also fails but
# TRANSIENTLY (503 / network flake). The earlier revision kept `$result` pointed at the
# ORIGINAL deterministic-payload failure — which Test-DigestDelivered treats as non-retryable —
# silently advancing cadence and abandoning what was actually a retryable delivery. THE fix:
# Resolve-DigestSendResult replaces the caller's $result with the degraded's ACTUAL result on
# any non-success, so its class drives the cadence decision.
$fullPayloadFail = @{ status='failed'; class='deterministic-payload'; http_status=400; error='content too long' }
$degradedTransient = @{ status='failed'; class='transient'; http_status=503; error='service unavailable' }
$degradedSent = @{ status='sent'; class='ok'; http_status=200; error=$null }
$degradedPermanent = @{ status='failed'; class='deterministic-permanent'; http_status=404; error='webhook gone' }
$degradedPayload = @{ status='failed'; class='deterministic-payload'; http_status=400; error='even degraded 400d' }

# Case A: no degraded attempt (fallback not triggered) → pass-through.
$rA = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $null
Check "resolver: no degraded -> pass-through class" 'deterministic-payload' $rA['class']

# Case B: degraded landed → rename status to 'degraded', class 'ok'; Test-DigestFullSuccess stays false.
$rB = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $degradedSent
Check "resolver: degraded sent -> status renamed to 'degraded'" 'degraded' $rB['status']
Check "resolver: degraded sent -> class ok" 'ok' $rB['class']
Check "resolver: degraded sent -> delivered? YES" $true (Test-DigestDelivered -Result $rB)
Check "resolver: degraded sent -> full success? NO (queue not shown)" $false (Test-DigestFullSuccess -Result $rB)

# Case C (THE fix): degraded failed transiently → preserve TRANSIENT class → cadence HOLDS.
$rC = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $degradedTransient
Check "resolver: degraded transient -> class preserved (transient, NOT the original payload)" `
    'transient' $rC['class']
Check "resolver: degraded transient -> delivered? NO (cadence must HOLD for retry — the fix)" `
    $false (Test-DigestDelivered -Result $rC)

# Case D: degraded failed permanently → preserve permanent → cadence advances (webhook dead).
$rD = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $degradedPermanent
Check "resolver: degraded permanent -> class preserved (deterministic-permanent)" `
    'deterministic-permanent' $rD['class']
Check "resolver: degraded permanent -> delivered? YES (webhook dead, no spam)" `
    $true (Test-DigestDelivered -Result $rD)

# Case E: degraded also 400d (theoretically impossible for a fixed short message; defensive).
$rE = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $degradedPayload
Check "resolver: degraded also 400 -> class preserved (deterministic-payload)" `
    'deterministic-payload' $rE['class']
Check "resolver: degraded also 400 -> delivered? YES (defensive spam-avoidance)" `
    $true (Test-DigestDelivered -Result $rE)

# --- Round 3, item 2: $ParkedPollErrors must respect the budget --------------------------------
# Reproducer: a candidate-server outage generates a spike of fetch errors (20+). The earlier
# revision appended each row unconditionally, blowing past $Budget and reintroducing the exact
# Discord 400 this PR was fixing. THE fix: route the row list through _AddSectionEntries so the
# same budget discipline governs it.
Write-Host ""
Write-Host "PR-gate regression (2026-08-30, round 3): ParkedPollErrors respects budget"

$errorSpike = @()
for ($i = 0; $i -lt 100; $i++) {
    $errorSpike += [PSCustomObject]@{
        thread_id = ("spirrow-voxelworld/T-parked-{0:D3}-fetch-error-with-long-detail" -f $i)
        reason = 'HTTP 503 upstream server temporarily unavailable — retrying next tick'
    }
}
$digest_errspike = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $now -LiveKeys @() `
    -HumanParked @() -ParkedPollErrors $errorSpike `
    -Budget $script:DigestBudget
CheckTrue "100-entry ParkedPollErrors spike still fits within budget" ($digest_errspike.Length -le $script:DigestBudget) $digest_errspike.Length
CheckTrue "count line still names the true total (100)" ($digest_errspike -match '取得失敗: 100 件') $digest_errspike.Substring(0, [Math]::Min(400, $digest_errspike.Length))
CheckTrue "budget-forced truncation surfaces via `+N 件（省略）` under the fetch-error section" `
    ($digest_errspike -match '\+\d+ 件（省略）') $digest_errspike

# =============================================================================================
# 停止中 section — T-sweep-intake-and-quarantine-stalls msg-5889 D-1 (Operator Board §F.1 row 3,
# RES-A-GAP): threads whose last message still ends in NEXT: human and has not moved for N hours,
# oldest first, age derived from $Now every render, unreadable timestamps listed as 経過不明.
# =============================================================================================
Write-Host ""
Write-Host "New-DailyDigest — 停止中 (末尾 NEXT: human のまま N h 以上) section (msg-5889 D-1)"

$shNow = [datetime]::Parse('2026-10-02T00:00:00Z').ToUniversalTime()
function New-ShRow {
    param([string]$Tid, $At, [string]$Lane = 'decision', [string]$Task = '', [switch]$NoProperty)
    $h = [ordered]@{ key = "p/$Tid"; project = 'p'; thread_id = $Tid; head_msg_id = "msg-$Tid";
                     token = 'human'; lane = $Lane; operator_task = $Task; protocol_violation = $false }
    if (-not $NoProperty) { $h['last_msg_at'] = $At }
    return [PSCustomObject]$h
}
function Get-ShSection {
    param([string]$Digest)
    $out = @(); $in = $false
    foreach ($l in ($Digest -split "`n")) {
        if ($l -match '^停止中（') { $in = $true; $out += $l; continue }
        if ($in -and ($l -eq '' -or $l -match '^飢餓 ')) { break }
        if ($in) { $out += $l }
    }
    return ,$out
}

# 0 件: the header is still emitted, with (該当なし), and it names the threshold.
$shEmpty = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $shNow -LiveKeys @() -HumanParked @()
$sec0 = Get-ShSection $shEmpty
Check "0 件 still emits the header with the default 24h threshold" `
    '停止中（末尾 NEXT: human のまま 24h 以上、古い順）: 0 件' $sec0[0]
Check "0 件 says (該当なし)" '  (該当なし)' $sec0[1]
CheckTrue "the header line does not start with 'NEXT:' (would read as a handoff)" `
    (-not (($shEmpty -split "`n") | Where-Object { $_ -match '^\s*NEXT:' })) $shEmpty

# Threshold, ordering, unknown age, legacy rows.
$shParked = @(
    (New-ShRow -Tid 'T-young'   -At '2026-10-01T14:00:00Z')                 # 10h  → not listed
    (New-ShRow -Tid 'T-30h'     -At '2026-09-30T18:00:00Z')                 # 30h
    (New-ShRow -Tid 'T-495h'    -At '2026-09-11T09:00:00Z')                 # 495h → oldest dated
    (New-ShRow -Tid 'T-exact'   -At '2026-10-01T00:00:00Z')                 # exactly 24h → listed (≥)
    (New-ShRow -Tid 'T-null'    -At $null)                                  # unknown → listed first
    (New-ShRow -Tid 'T-garbage' -At 'not a time')                           # unknown → listed first
    (New-ShRow -Tid 'T-legacy'  -At $null -NoProperty)                      # no property → not considered
    (New-ShRow -Tid 'T-op'      -At '2026-09-29T00:00:00Z' -Lane 'operator_work' -Task 'clear quarantine')
    (New-ShRow -Tid 'T-mis'     -At '2026-09-28T00:00:00Z' -Lane 'misroute')
)
$shDigest = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $shNow -LiveKeys @() -HumanParked $shParked
$sec = Get-ShSection $shDigest
Check "header counts only rows at or past N (and unknown-age rows)" `
    '停止中（末尾 NEXT: human のまま 24h 以上、古い順）: 7 件' $sec[0]
$rowKeys = @($sec | Select-Object -Skip 1 | ForEach-Object { ($_.Trim() -split '\s+')[0] })
Check "rows are unknown-age first, then oldest first" `
    'p/T-garbage,p/T-null,p/T-495h,p/T-mis,p/T-op,p/T-30h,p/T-exact' ($rowKeys -join ',')
CheckTrue "a 10h-old park is not listed under a 24h threshold" (-not ($sec -match 'T-young')) ($sec -join "`n")
CheckTrue "a row without a last_msg_at property is not considered" (-not ($sec -match 'T-legacy')) ($sec -join "`n")
CheckTrue "unknown age is said out loud" (@($sec -match 'p/T-null .*経過不明').Count -eq 1) ($sec -join "`n")
CheckTrue "dated rows carry the age derived from Now (495h → 20d 15h)" (@($sec -match 'p/T-495h .*20d 15h').Count -eq 1) ($sec -join "`n")
CheckTrue "operator lane is tagged as in 判断待ち" (@($sec -match 'p/T-op .*\[operator 作業\] clear quarantine').Count -eq 1) ($sec -join "`n")
CheckTrue "misroute lane is tagged as in 判断待ち" (@($sec -match 'p/T-mis .*\[宛先誤り').Count -eq 1) ($sec -join "`n")
CheckTrue "判断待ち is unchanged by the new section (7 decisions + 1 operator + 1 misroute)" `
    ($shDigest -match '判断待ち: 7 件（ほか operator 作業 1 件 / 宛先誤り 1 件）') $shDigest

# The age is derived from $Now on every render (nothing is persisted): the same input rendered a
# day earlier drops the rows that were not yet N hours old then.
$shEarlier = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $shNow.AddHours(-24) -LiveKeys @() -HumanParked $shParked
Check "a render 24h earlier lists fewer rows (T-30h and T-exact were under 24h then)" `
    '停止中（末尾 NEXT: human のまま 24h 以上、古い順）: 5 件' (Get-ShSection $shEarlier)[0]

# The threshold is a parameter, and the header names it.
$sh72 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $shNow -LiveKeys @() -HumanParked $shParked -StaleHumanThreshold ([TimeSpan]::FromHours(72))
Check "a 72h threshold is named in the header and filters accordingly" `
    '停止中（末尾 NEXT: human のまま 72h 以上、古い順）: 5 件' (Get-ShSection $sh72)[0]

# The section has a floor in the reserve ladder like every other row-emitting section: a large
# 停止中 list plus a large 判断待ち list and a 飢餓 list must all fit, each with at least one row.
$shMany = @()
for ($i = 0; $i -lt 60; $i++) {
    $shMany += New-ShRow -Tid ("T-stale-human-with-a-realistically-long-thread-name-{0:D3}" -f $i) -At $shNow.AddHours(-30 - $i).ToString('o')
}
$shStarvedState = @{}
for ($i = 0; $i -lt 10; $i++) {
    $shStarvedState["p/T-starved-$i"] = @{ last_evaluated_at = $shNow.AddDays(-3).ToString('o'); first_seen_at = $shNow.AddDays(-9).ToString('o') }
}
$shBudgeted = New-DailyDigest -QuarantineState @{} -EvaluatedState $shStarvedState -HeadsByProject @{} -ControlByProject @{} `
    -Now $shNow -LiveKeys @($shStarvedState.Keys) -HumanParked $shMany -Budget $script:DigestBudget
CheckTrue "60 parked + 60 停止中 + 10 飢餓 fit the shipped budget" ($shBudgeted.Length -le $script:DigestBudget) $shBudgeted.Length
$shRows = Get-DigestRowCounts -Digest $shBudgeted
CheckTrue "判断待ち keeps its floor" ($shRows.parked -ge 1) ($shRows | Out-String)
CheckTrue "停止中 keeps its floor" ($shRows.stalehuman -ge 1) ($shRows | Out-String)
CheckTrue "飢餓 keeps its floor after 停止中" ($shRows.starved -ge 1) ($shRows | Out-String)
CheckTrue "停止中 header keeps the true total (60) when rows are dropped" ($shBudgeted -match '停止中（[^）]*）: 60 件') $shBudgeted

# =============================================================================================
# T-next-line-carries-who-not-why Slice 3 — the stop-reason line (magickit msg-1015 v11 §1).
# =============================================================================================
Write-Host ""
Write-Host "Get-StopClassDigestLines — why each open NEXT: none thread stopped"

# Captured the way the caller binds it (a [string[]] parameter / a variable), which unrolls the
# `, @()` the function returns; wrapping the call in @() would count the wrapper itself.
$scNone = Get-StopClassDigestLines -ByProject @{}
Check "no project reported and none failed -> no lines (digest unchanged)" 0 $scNone.Count
$scA = [PSCustomObject]@{ counts = [PSCustomObject]@{ done = 2; blocked_on = 1; unclassified = 2; human_close = 1 }; unclassified = @('T-a', 'T-b') }
$scB = [PSCustomObject]@{ counts = [PSCustomObject]@{ done = 0; blocked_on = 0; unclassified = 1; human_close = 0 }; unclassified = @('T-c') }
$scLines = Get-StopClassDigestLines -ByProject @{ 'p1' = $scA; 'p2' = $scB }
Check "counts are summed over projects" `
    '停止理由（決着・待ち）: 決着 2 / 着手条件待ち 1 / 未分類 3 / 人の close 1' $scLines[0]
Check "unclassified threads are named project/thread" '  未分類: p1/T-a, p1/T-b, p2/T-c' $scLines[1]
Check "the block ends with a blank separator" '' $scLines[2]
$scFailed = Get-StopClassDigestLines -ByProject @{ 'p1' = $scB } -Failed @('p9')
CheckTrue "a project whose tick failed is named, not counted as zero" ($scFailed[0] -match '取得失敗: p9') $scFailed[0]
$scLong = [PSCustomObject]@{ counts = [PSCustomObject]@{ done = 0; blocked_on = 0; unclassified = 40; human_close = 0 }; unclassified = @(0..39 | ForEach-Object { "T-a-long-thread-name-$_" }) }
$scLongLines = Get-StopClassDigestLines -ByProject @{ 'p' = $scLong }
CheckTrue "the unclassified list is capped at 300 chars" ($scLongLines[1].Length -le 300) $scLongLines[1].Length
$scDigest = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now ([datetime]::Parse('2026-10-03T00:00:00Z')) -LiveKeys @() -StopClassLines $scLines
CheckTrue "New-DailyDigest renders the stop-reason line" ($scDigest -match '停止理由（決着・待ち）: 決着 2') $scDigest
$scPlain = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now ([datetime]::Parse('2026-10-03T00:00:00Z')) -LiveKeys @()
CheckTrue "without -StopClassLines the digest has no stop-reason line" (-not ($scPlain -match '停止理由')) $scPlain

# =============================================================================================
# Slice 3b S3b-1 (Bohr msg-6525) — projects declared in sweep.json are scanned with no sweep entry.
# =============================================================================================
Write-Host ""
Write-Host "Get-SweepDeclaredProjects / Invoke-DeclaredProjectsParkWake — the sweep.json projects key"

function Invoke-DeclaredRead {
    param([string]$Json)
    $tmp = New-TemporaryFile
    try {
        [System.IO.File]::WriteAllText($tmp.FullName, $Json)
        return Get-SweepDeclaredProjects -Path $tmp.FullName
    }
    finally { Remove-Item -LiteralPath $tmp.FullName -Force -ErrorAction SilentlyContinue }
}
$cand = '"candidates": [ { "project": "p-cand", "thread_id": "t", "repo_dir": "C:/x" } ]'

$dpAbsent = Invoke-DeclaredRead "{ $cand }"
Check "no projects key -> no declared project" 0 @($dpAbsent.projects).Count
Check "no projects key -> no error (behaviour unchanged)" $null $dpAbsent.error
$dpArrayRoot = Invoke-DeclaredRead '[ { "project": "p", "thread_id": "t", "repo_dir": "C:/x" } ]'
Check "a legacy array root reads as no projects" 0 @($dpArrayRoot.projects).Count
Check "a legacy array root is not an error" $null $dpArrayRoot.error
$dpOk = Invoke-DeclaredRead "{ ""projects"": [ ""spirrow-magickit"", "" p-cand "", ""spirrow-magickit"" ], $cand }"
Check "projects are read, trimmed and de-duplicated" 'p-cand,spirrow-magickit' ((@($dpOk.projects)) -join ',')
Check "a well-formed projects key has no error" $null $dpOk.error
$dpOne = Invoke-DeclaredRead "{ ""projects"": [ ""spirrow-magickit"" ], $cand }"
Check "a one-element projects array is read (not unrolled into a string)" 'spirrow-magickit' ((@($dpOne.projects)) -join ',')
Check "a one-element projects array has no error" $null $dpOne.error
$dpEmpty = Invoke-DeclaredRead "{ ""projects"": [], $cand }"
Check "an empty projects array is not an error" $null $dpEmpty.error
foreach ($bad in @('"spirrow-magickit"', '{ "a": 1 }', 'null', '[ "ok", "" ]', '[ "ok", 3 ]')) {
    $dpBad = Invoke-DeclaredRead "{ ""projects"": $bad, $cand }"
    CheckTrue "a malformed projects key ($bad) is reported, not read as empty" ($null -ne $dpBad.error) ($dpBad | Out-String)
    Check "a malformed projects key ($bad) scans nothing" 0 @($dpBad.projects).Count
}
$dpDeep = Invoke-DeclaredRead "{ ""projects"": [ ""ok"", { ""a"": { ""b"": { ""c"": { ""d"": { ""e"": ""deep-leaf"" } } } } } ], $cand }"
CheckTrue "a nested non-string entry is shown in full in the error (no depth-2 truncation)" `
    (($dpDeep.error -match 'deep-leaf') -and ($dpDeep.error -notmatch 'System\.Collections')) $dpDeep.error

# The scan, with the three probes it calls stubbed. Each tick JSON has the shape park_wake prints.
$script:parkWakeCalls = @()
$script:controlFor = @{ 'p-held' = [PSCustomObject]@{ desired_state = 'hold'; observed_state = 'hold' } }
function Invoke-ControlProbe { param([string]$Project) return $script:controlFor[$Project] }
function Invoke-ParkWakeTick {
    param([string]$Project)
    $script:parkWakeCalls += $Project
    if ($Project -eq 'p-broken') { return $null }   # listing unreadable -> the wrapper returns $null
    return [PSCustomObject]@{
        counts = [PSCustomObject]@{ done = 0; blocked_on = 0; unclassified = 1; human_close = 0 }
        unclassified = @('T-none-without-stop')
    }
}
$scan = Invoke-DeclaredProjectsParkWake `
    -Declared @{ projects = @('p-cand', 'p-broken', 'p-declared', 'p-held'); error = $null } `
    -CandidateProjects @('p-cand')
Check "only declared projects no candidate names are ticked, held ones skipped" `
    'p-broken,p-declared' (($script:parkWakeCalls | Sort-Object) -join ',')
$scanLines = Get-StopClassDigestLines -ByProject $scan.byProject -Failed $scan.failed
CheckTrue "a STOP-less NEXT: none in a declared-only project is counted unclassified" `
    ($scanLines[0] -match '未分類 1') $scanLines[0]
Check "and named by project/thread" '  未分類: p-declared/T-none-without-stop' $scanLines[1]
CheckTrue "a declared project whose listing failed is named as not scanned" `
    ($scanLines[0] -match '取得失敗: p-broken') $scanLines[0]
$script:parkWakeCalls = @()
$scanBad = Invoke-DeclaredProjectsParkWake -Declared @{ projects = @(); error = 'bad' } -CandidateProjects @('p-cand')
Check "a malformed projects key ticks nothing" 0 $script:parkWakeCalls.Count
CheckTrue "a malformed projects key is named in the digest" `
    ((Get-StopClassDigestLines -ByProject $scanBad.byProject -Failed $scanBad.failed)[0] -match '取得失敗: sweep.json:projects') ''
$script:parkWakeCalls = @()
$scanNone = Invoke-DeclaredProjectsParkWake -Declared @{ projects = @(); error = $null } -CandidateProjects @('p-cand')
Check "no declared project -> nothing ticked" 0 $script:parkWakeCalls.Count
Check "no declared project -> nothing failed" 0 @($scanNone.failed).Count
Check "no declared project -> digest unchanged" 0 (Get-StopClassDigestLines -ByProject $scanNone.byProject -Failed $scanNone.failed).Count

# Get-AutoGateProjects (T-gate-fires-on-pr-open, PR #512 review): a PR whose project has no candidate.
$agClones = [ordered]@{ 'p-cand' = 'clone-a'; 'p-idle' = 'clone-b'; 'p-held' = 'clone-c'; 'p-cand-held' = 'clone-d' }
Check "1c scans a clones project no candidate names, not a held one or a candidate that failed HOLD" `
    'p-cand,p-idle' ((Get-AutoGateProjects -PassedHold @('p-cand') -CandidateProjects @('p-cand', 'p-cand-held') -Clones $agClones) -join ',')
Check "1c keeps a candidate project with no clones entry, so its error is reported" `
    'p-idle,p-noclone' ((Get-AutoGateProjects -PassedHold @('p-noclone') -CandidateProjects @('p-noclone') -Clones ([ordered]@{ 'p-idle' = 'clone-b' })) -join ',')
Check "1c with no candidate project passing and no clones -> nothing to scan" `
    0 @(Get-AutoGateProjects -PassedHold @() -CandidateProjects @('p') -Clones ([ordered]@{})).Count

# PR #512 review (msg-7820 #1): the `-Clones` production hands over, built the way production builds
# it — sweep.json text through ConvertFrom-Json, then ConvertFrom-SweepIntakeConfig (the
# $sweepIntakeConfig.clones of the 1c call site). The review read the PSCustomObject straight out of
# ConvertFrom-Json as the input; the reader turns it into an OrderedDictionary first, so `.Keys`
# names the projects. Fed this way, the cases above must give the same answers.
. (Join-Path $repoRoot 'deploy/lib/UnregisteredIntake.ps1')
function ConvertTo-ProductionClones {
    param([string]$Json)
    return (ConvertFrom-SweepIntakeConfig -Raw ($Json | ConvertFrom-Json) -Source 'test').clones
}
$agProdClones = ConvertTo-ProductionClones '{"clones":{"p-cand":"C:/c/a","p-idle":"C:/c/b","p-held":"C:/c/c","p-cand-held":"C:/c/d"}}'
CheckTrue "1c production clones are a dictionary, not the ConvertFrom-Json PSCustomObject" `
    ($agProdClones -is [System.Collections.IDictionary]) ($agProdClones.GetType().FullName)
Check "1c (sweep.json path) scans an idle clones project, not a held one or a candidate that failed HOLD" `
    'p-cand,p-idle' ((Get-AutoGateProjects -PassedHold @('p-cand') -CandidateProjects @('p-cand', 'p-cand-held') -Clones $agProdClones) -join ',')
Check "1c (sweep.json path) keeps a candidate project with no clones entry" `
    'p-idle,p-noclone' ((Get-AutoGateProjects -PassedHold @('p-noclone') -CandidateProjects @('p-noclone') -Clones (ConvertTo-ProductionClones '{"clones":{"p-idle":"C:/c/b"}}')) -join ',')
Check "1c (sweep.json path) with an empty clones object and no candidate passing -> nothing to scan" `
    0 @(Get-AutoGateProjects -PassedHold @() -CandidateProjects @('p') -Clones (ConvertTo-ProductionClones '{"clones":{}}')).Count
Check "1c (sweep.json path) with no clones key at all -> nothing to scan" `
    0 @(Get-AutoGateProjects -PassedHold @() -CandidateProjects @('p') -Clones (ConvertTo-ProductionClones '{}')).Count

# =============================================================================================
# T-D8-codex-backend-adr14-15-amendment (Bohr msg-6582 gap 1, Einstein msg-6587): the N-3
# router's fail-safe token reaches the digest, so "always Gemini" cannot go unnoticed (msg-6477).
# =============================================================================================
Write-Host ""
Write-Host "N-3 routing unresolved — conductor output token -> digest line"

Check "the token matches the Python side's WARNING token" 'n3-routing-unresolved' $N3UnresolvedToken
$n3Out = @('conductor: round 1',
           'WARNING spirrow_mindwire.naysayer.n3_routing: n3-routing-unresolved: trusted side unreadable; routing to gemini',
           'conductor: done',
           'WARNING spirrow_mindwire.naysayer.n3_routing: n3-routing-unresolved: trusted side unreadable; routing to gemini')
Check "two token lines in the output -> count 2" 2 (Get-N3UnresolvedCount -Output $n3Out)
Check "output without the token -> count 0" 0 (Get-N3UnresolvedCount -Output @('conductor: round 1', 'conductor: done'))
Check "a single scalar line without the token -> count 0 (array-vs-scalar)" 0 (Get-N3UnresolvedCount -Output 'conductor: done')
Check "null output -> count 0" 0 (Get-N3UnresolvedCount -Output $null)

$n3State = @{}
Add-N3UnresolvedCount -State $n3State -Repo '/repos/lexora' -Count 2
Add-N3UnresolvedCount -State $n3State -Repo '/repos/lexora' -Count 1
Add-N3UnresolvedCount -State $n3State -Repo '/repos/mindwire' -Count 0
Check "counts accumulate per repo across runs" 3 ([int]$n3State['/repos/lexora'])
CheckTrue "a zero count adds no entry" (-not $n3State.ContainsKey('/repos/mindwire')) ($n3State.Keys -join ',')

$n3None = Get-N3UnresolvedDigestLines -Counts @{}
Check "nothing counted -> no lines (digest unchanged)" 0 $n3None.Count
$n3NullLines = Get-N3UnresolvedDigestLines -Counts $null
Check "null state -> no lines" 0 $n3NullLines.Count
$n3Lines = Get-N3UnresolvedDigestLines -Counts $n3State
CheckTrue "the row names the repo, the count and the fail-safe" `
    ($n3Lines[1] -match [regex]::Escape('/repos/lexora') -and $n3Lines[1] -match 'n3-routing-unresolved x3' -and $n3Lines[1] -match 'routed to Gemini \(fail-safe\)') $n3Lines[1]
Check "the block ends with a blank separator" '' $n3Lines[$n3Lines.Count - 1]

$n3Digest = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now ([datetime]::Parse('2026-10-04T00:00:00Z')) -LiveKeys @() `
    -N3UnresolvedLines (Get-N3UnresolvedDigestLines -Counts (@{ '/repos/lexora' = 0 + (Get-N3UnresolvedCount -Output $n3Out) }))
CheckTrue "output with the token -> the digest carries the N-3 line" ($n3Digest -match 'routed to Gemini \(fail-safe\)') $n3Digest
$n3Quiet = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now ([datetime]::Parse('2026-10-04T00:00:00Z')) -LiveKeys @() `
    -N3UnresolvedLines (Get-N3UnresolvedDigestLines -Counts (@{ '/repos/lexora' = (Get-N3UnresolvedCount -Output @('conductor: done')) }))
CheckTrue "output without the token -> no N-3 line in the digest" (-not ($n3Quiet -match 'n3-routing-unresolved')) $n3Quiet

# =============================================================================================
# T-decider-conductor-hook DECIDED 2e-1c / 2e-2 (Bohr msg-5141, Einstein msg-5142 / msg-5144):
# merge waits leave the 判断待ち list for their own section, and a row Jev annotated carries one
# "Jev: should_ask_human=p …" line, lower p listed lower. Display only.
# =============================================================================================
Write-Host ""
Write-Host "New-DailyDigest — merge 待ち section (2e-1c) and Jev annotation (2e-2)"

function New-JvRow {
    param([string]$Tid, [string]$Lane = 'decision', $Score = $null, [string]$Line = '')
    $h = [ordered]@{ key = "p/$Tid"; project = 'p'; thread_id = $Tid; head_msg_id = "msg-$Tid";
                     token = 'human'; lane = $Lane; operator_task = ''; protocol_violation = $false }
    if ($null -ne $Score) { $h['jev_ask_score'] = $Score; $h['jev_line'] = $Line }
    return [PSCustomObject]$h
}
function Get-SectionLines {
    param([string]$Digest, [string]$HeadPattern)
    $out = @(); $in = $false
    foreach ($l in ($Digest -split "`n")) {
        if ($l -match $HeadPattern) { $in = $true; $out += $l; continue }
        if ($in -and $l -eq '') { break }
        if ($in) { $out += $l }
    }
    return ,$out
}
$jvLow  = 'Jev: should_ask_human=0.05（未検証、AUC 未確立）— R2'
$jvMid  = 'Jev: should_ask_human=0.40（未検証、AUC 未確立）— R4'
$jvHigh = 'Jev: should_ask_human=0.90（未検証、AUC 未確立）— 該当ルールなし'
$jvParked = @(
    (New-JvRow -Tid 'T-low'   -Score 0.05 -Line $jvLow)
    (New-JvRow -Tid 'T-merge' -Lane 'merge_wait')
    (New-JvRow -Tid 'T-plain')
    (New-JvRow -Tid 'T-high'  -Score 0.9 -Line $jvHigh)
    (New-JvRow -Tid 'T-mid'   -Score 0.4 -Line $jvMid)
    (New-JvRow -Tid 'T-plain2')
)
$jvDigest = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -HumanParked $jvParked -Budget $script:DigestBudget
$jvSec = Get-SectionLines $jvDigest '^判断待ち: '
Check "判断待ち counts decisions only (merge wait excluded)" '判断待ち: 5 件' $jvSec[0]
CheckTrue "the merge-wait count is no longer appended to the 判断待ち header" (-not ($jvSec[0] -match 'merge')) $jvSec[0]
CheckTrue "no merge-wait row in 判断待ち" (-not ($jvSec -match 'T-merge')) ($jvSec -join "`n")
$jvRowKeys = @($jvSec | Select-Object -Skip 1 | Where-Object { $_ -match '^  p/' } | ForEach-Object { ($_.Trim() -split '\s+')[0] })
Check "unannotated rows first in their order, then by should_ask_human, lowest last" `
    'p/T-plain,p/T-plain2,p/T-high,p/T-mid,p/T-low' ($jvRowKeys -join ',')
$lowAt = [array]::IndexOf($jvSec, ($jvSec | Where-Object { $_ -match '^  p/T-low ' } | Select-Object -First 1))
Check "the Jev line sits directly under its row, indented as a continuation" "    $jvLow" $jvSec[$lowAt + 1]
Check "one Jev line per annotated row and none for the others" 3 @($jvSec | Where-Object { $_ -match '^    Jev: ' }).Count
$mwSec = Get-SectionLines $jvDigest '^merge 待ち（'
Check "merge waits get their own section" 'merge 待ち（APPROVE 済み・判断不要、PR 一覧で merge）: 1 件' $mwSec[0]
Check "and its row" '  p/T-merge   [msg-T-merge]' $mwSec[1]
$jvCounts = Get-DigestRowCounts $jvDigest
Check "the row counter sees 5 判断待ち rows (Jev lines are continuations)" 5 $jvCounts.parked
Check "the row counter sees 1 merge-wait row" 1 $jvCounts.mergewait
CheckTrue "digest with Jev lines fits the budget" ($jvDigest.Length -le $script:DigestBudget) $jvDigest.Length

# No merge wait → no section (budget), and a merge-wait-only day says 判断待ち: 0 件 (該当なし).
$noMw = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -HumanParked @((New-JvRow -Tid 'T-plain'))
CheckTrue "no merge wait -> no merge-wait section" (-not ($noMw -match 'merge 待ち（')) $noMw
$onlyMw = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -HumanParked @((New-JvRow -Tid 'T-merge' -Lane 'merge_wait'))
$omSec = Get-SectionLines $onlyMw '^判断待ち: '
Check "merge waits only -> 判断待ち: 0 件" '判断待ち: 0 件' $omSec[0]
Check "merge waits only -> (該当なし)" '  (該当なし)' $omSec[1]
CheckTrue "merge waits only -> the merge-wait section carries it" ($onlyMw -match 'merge 待ち（APPROVE 済み・判断不要、PR 一覧で merge）: 1 件') $onlyMw

# #465 PR-gate (msg-6631, upheld by the human): each header counts exactly the rows listed under
# it. Every lane at once — 2 decisions, 1 operator, 1 misroute, 3 merge waits — and the counts are
# checked against the rows actually emitted, not against a second tally of the input.
$mixed = @(
    (New-JvRow -Tid 'T-d1')
    (New-JvRow -Tid 'T-mw1' -Lane 'merge_wait')
    (New-JvRow -Tid 'T-op'  -Lane 'operator_work')
    (New-JvRow -Tid 'T-mw2' -Lane 'merge_wait')
    (New-JvRow -Tid 'T-mis' -Lane 'misroute')
    (New-JvRow -Tid 'T-d2')
    (New-JvRow -Tid 'T-mw3' -Lane 'merge_wait')
)
$mxDigest = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -HumanParked $mixed -Budget $script:DigestBudget
$mxSec = Get-SectionLines $mxDigest '^判断待ち: '
Check "mixed lanes -> header counts decisions, names operator / misroute, excludes merge waits" `
    '判断待ち: 2 件（ほか operator 作業 1 件 / 宛先誤り 1 件）' $mxSec[0]
$mxRows = @($mxSec | Select-Object -Skip 1 | Where-Object { $_ -match '^  p/' })
Check "mixed lanes -> 判断待ち lists decisions + operator + misroute rows (no merge wait)" 4 $mxRows.Count
CheckTrue "mixed lanes -> no merge-wait row under 判断待ち" (-not ($mxSec -match 'T-mw')) ($mxSec -join "`n")
$mxMw = Get-SectionLines $mxDigest '^merge 待ち（'
Check "mixed lanes -> merge-wait header count" 'merge 待ち（APPROVE 済み・判断不要、PR 一覧で merge）: 3 件' $mxMw[0]
Check "mixed lanes -> merge-wait header count equals its rows" 3 @($mxMw | Select-Object -Skip 1 | Where-Object { $_ -match '^  p/T-mw' }).Count

# Many merge waits under the shipped budget: the section keeps its floor and the total fits.
$manyMw = @()
for ($i = 0; $i -lt 40; $i++) { $manyMw += (New-JvRow -Tid ("T-merge-wait-pr-{0:D2}-approved-and-waiting" -f $i) -Lane 'merge_wait') }
$manyMw += (New-JvRow -Tid 'T-decision' -Score 0.3 -Line $jvMid)
$mwBig = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -HumanParked $manyMw -Budget $script:DigestBudget
CheckTrue "40 merge waits fit the budget" ($mwBig.Length -le $script:DigestBudget) $mwBig.Length
$mwBigCounts = Get-DigestRowCounts $mwBig
Check "the decision row survives 40 merge waits" 1 $mwBigCounts.parked
CheckTrue "the merge-wait section keeps a floor of one row" ($mwBigCounts.mergewait -ge 1) $mwBigCounts.mergewait
CheckTrue "truncated merge waits are reported" ($mwBig -match '\+\d+ 件（省略）') $mwBig

# --- T-digest-lacks-project-liveness-view: follow-up results and the section placement ----------
Write-Host 'liveness follow-ups fold into the send result (R-11 / R-12)'
$fullOk = @{ status='sent'; class='ok'; http_status=200; error=$null }
$fuOk = @{ status='sent'; class='ok'; http_status=200; error=$null }
$fuFail = @{ status='failed'; class='transient'; http_status=503; error='service unavailable' }
$rF0 = Resolve-DigestSendResult -FullResult $fullOk -FollowUpResults @($fuOk, $fuOk)
Check "follow-ups all landed -> full success kept" $true (Test-DigestFullSuccess -Result $rF0)
$rF1 = Resolve-DigestSendResult -FullResult $fullOk -FollowUpResults @($fuOk, $fuFail)
Check "a follow-up missing -> degraded" 'degraded' $rF1['status']
Check "a follow-up missing -> still delivered (no resend of the digest)" $true (Test-DigestDelivered -Result $rF1)
Check "a follow-up missing -> not a full success (the warning stays lit)" $false (Test-DigestFullSuccess -Result $rF1)
CheckTrue "a follow-up missing -> the error names part 2/2" ($rF1['error'] -match '2/2') $rF1['error']
$rF2 = Resolve-DigestSendResult -FullResult $fullPayloadFail -DegradedResult $degradedSent -FollowUpResults @($fuFail)
Check "follow-ups never upgrade or replace a non-full result" 'full-payload rejected, degraded landed' $rF2['error']
$rF3 = Resolve-DigestSendResult -FullResult $fullOk
Check "no follow-ups -> pass-through" $true (Test-DigestFullSuccess -Result $rF3)

Write-Host 'liveness section sits right under the summary line'
$livLines = @('3 projects — attention: 1 critical / 0 watch / 0 hygiene · states U1/D2 · open 2 · PR 0',
              'プロジェクト liveness（日数は last_activity_at の投稿者申告値に依存）',
              'p1 UNTRACKED · dark 2/2 (oldest 9d)')
$withLiv = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -Budget $script:DigestBudget -ProjectLivenessLines $livLines
$withoutLiv = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -LiveKeys @() -Budget $script:DigestBudget
$wl = $withLiv -split "`n"
$sumIdx = [array]::IndexOf($wl, ($wl | Where-Object { $_ -like 'human-parked *' } | Select-Object -First 1))
Check "L0 is the first line after the summary block" $livLines[0] $wl[$sumIdx + 2]
Check "L1 follows L0" $livLines[2] $wl[$sumIdx + 4]
Check "a blank line closes the section" '' $wl[$sumIdx + 5]
Check "without the parameter the digest is unchanged" $withoutLiv (($wl[0..($sumIdx + 1)] + $wl[($sumIdx + 6)..($wl.Count - 1)]) -join "`n")

# msg-9346 §1 (Bohr) + msg-9347 / msg-9560 (Einstein): L1 is off the budget ladder, so the ladder
# must see L0 and L1 as a fixed cost deducted first. Measured on the FINAL string New-DailyDigest
# returns — the exact payload Send-Notification posts — with L0 at its 140-char cap, L1 at its
# 400-char cap (newlines included, as the lib counts it) and every other section overflowing (the
# saturated case-(ii) shape above).
Write-Host 'liveness at its caps + saturated sections: the sent digest still fits the budget'
$capL0 = ('L0 ' + ('x' * 137))
$capL1 = @('プロジェクト liveness（日数は last_activity_at の投稿者申告値に依存）')
$l1Cost = $capL1[0].Length + 1
$k = 0
while ($l1Cost -lt 400) {
    $room = 400 - $l1Cost - 1
    $line = ("p{0:d2} STALLED · stale " -f $k) + ('y' * [math]::Max(0, [math]::Min(80, $room - 18)))
    if ($line.Length -gt $room) { $line = $line.Substring(0, $room) }
    $capL1 += $line; $l1Cost += $line.Length + 1; $k++
}
CheckTrue 'fixture: L0 is exactly 140 chars' ($capL0.Length -eq 140) $capL0.Length
CheckTrue 'fixture: L1 costs exactly 400 chars' ($l1Cost -eq 400) $l1Cost
$capStarved = New-F1StarvedState -Count 5 -Now $f1Now
$capDigest = New-DailyDigest -QuarantineState (New-F1QuarantineSet -Count 12 -Now $f1Now) `
    -EvaluatedState $capStarved -HeadsByProject @{} -ControlByProject @{} -Now $f1Now `
    -LiveKeys @($capStarved.Keys) -HumanParked $f1Parked -PendingDecisionsState $f1Pending `
    -ParkedPollErrors @() -Budget $script:DigestBudget -ProjectLivenessLines (@($capL0) + $capL1)
CheckTrue "the sent digest (L0 140 + L1 400 + saturated sections) is <= $($script:DigestBudget) chars" `
    ($capDigest.Length -le $script:DigestBudget) $capDigest.Length
$capLines = $capDigest -split "`n"
CheckTrue 'every L0 / L1 line is in the sent digest, uncut' `
    (@(@($capL0) + $capL1 | Where-Object { $capLines -notcontains $_ }).Count -eq 0)
CheckTrue 'the other sections were actually squeezed (the case is saturated)' ($capDigest -match '\+\d+ 件（省略') $capDigest


# =============================================================================================
# T-daily-digest-over-discord-limit-drops-body (Fermi msg-10537; Bohr msg-10539 / msg-10541;
# Einstein msg-10540 / go). conductor-2026-12-01.log 09:03:39: the digest rendered 2067 chars against
# the 1950 budget (the ladder bounds rows, not the always-emitted lines), Discord answered 400, and
# only the 78-char degraded message arrived. Now: render on the whole-body budget, then cut into
# <= $DigestMaxParts messages of <= $DigestBudget chars each.
# =============================================================================================
Write-Host ""
Write-Host "Daily digest split — render on the whole body, send per message (T-daily-digest-over-discord-limit-drops-body)"

function Get-SplitBodyLines {
    # The rendered lines a split carries, with the splitter's own additions removed: the
    # continuation header of parts 2..m, the first part's `（続き N 通）` tail and the cap line.
    param([string[]]$Parts)
    $out = @()
    $m = $Parts.Count
    for ($k = 0; $k -lt $m; $k++) {
        $ls = @($Parts[$k] -split "`n")
        $from = 0; $to = $ls.Count - 1
        if ($k -gt 0) { $from = 1 }
        if ($k -eq 0 -and $m -gt 1) { $to-- }
        if ($k -eq $m - 1 -and $ls[$to] -match '^\+\d+ 行省略（\d+ 通の上限）$') { $to-- }
        for ($i = $from; $i -le $to; $i++) { $out += , $ls[$i] }
    }
    return , $out
}
function Test-SplitBounds {
    param([string]$CaseName, $Split, [int]$PartBudget, [int]$MaxParts)
    $parts = @($Split.Parts)
    CheckTrue "$CaseName — $($parts.Count) part(s), <= $MaxParts" ($parts.Count -ge 1 -and $parts.Count -le $MaxParts) $parts.Count
    $over = @($parts | Where-Object { $_.Length -gt $PartBudget })
    CheckTrue "$CaseName — every part <= $PartBudget chars" ($over.Count -eq 0) (($parts | ForEach-Object { $_.Length }) -join '/')
}

$sPB = $script:DigestBudget
$sMP = $script:DigestMaxParts
CheckTrue "shipped `$DigestMaxParts is 8 (Bohr msg-10555)" ($sMP -eq 8) $sMP
$sGeo = Get-DigestSplitGeometry -PartBudget $sPB -MaxParts $sMP -LineCount 100
$sRB = Get-DigestRenderBudget -PartBudget $sPB -MaxParts $sMP
CheckTrue "whole-body render budget ($sRB) = MaxParts × (body cap $($sGeo.BodyCap) + 1) − 1, every splitter addition deducted" `
    ($sRB -eq ($sMP * ((Get-DigestSplitGeometry -PartBudget $sPB -MaxParts $sMP -LineCount ($sPB * $sMP)).BodyCap + 1) - 1)) $sRB
CheckTrue "body cap leaves room for the widest header and tail in one message" `
    (($sGeo.BodyCap + 1 + $sGeo.HeadMax + 1 + $sGeo.TailMax) -le $sPB) "cap=$($sGeo.BodyCap) head=$($sGeo.HeadMax) tail=$($sGeo.TailMax)"

# --- (a) the 2026-12-01 load: 隔離 4 / 飢餓 12 / human 駐機 39 (all >= 24h) / liveness block -------
$r1Now = [datetime]::Parse('2026-12-01T00:03:39Z').ToUniversalTime()
$r1Question = 'Should the digest be split across messages or should the renderer cap the queue fi'
# Row widths follow production (state/pending-decisions.json read on 2026-12-02, 265 rows): thread
# keys average 53 chars, every composed question reaches the 80-char cap. The Jev line is the
# spirrow_mindwire.decider.annotation wording.
$r1Jev = 'Jev: should_ask_human=0.42（未検証、AUC 未確立）— R3'
$r1Parked = @()
$r1Pending = @{}
for ($i = 0; $i -lt 39; $i++) {
    $k = "spirrow-mindwire/T-1201-parked-thread-{0:D2}-waiting-human" -f $i
    $head = "msg-{0}" -f (10000 + $i)
    $row = [ordered]@{ key = $k; project = 'spirrow-mindwire'; thread_id = ($k -split '/', 2)[1]; head_msg_id = $head
                       token = 'human'; lane = 'decision'; operator_task = ''; protocol_violation = $false
                       last_msg_at = $r1Now.AddHours(-25 - $i).ToString('o') }
    if ($i % 2 -eq 0) { $row['jev_ask_score'] = 0.9 - ($i / 100.0); $row['jev_line'] = $r1Jev }
    $r1Parked += [PSCustomObject]$row
    $r1Pending[$k] = [PSCustomObject]@{
        signature = "human:$head"
        envelope  = [PSCustomObject]@{ composer_status = 'ok'; output = [PSCustomObject]@{ question = $r1Question } }
    }
}
$r1Starved = @{}
for ($i = 0; $i -lt 12; $i++) {
    $r1Starved["spirrow-mindwire/T-1201-starved-candidate-{0:D2}" -f $i] = @{ last_evaluated_at = $r1Now.AddHours(-25 - $i).ToString('o') }
}
$r1Quar = New-F1QuarantineSet -Count 4 -Now $r1Now
$r1L0 = ('L0 ' + ('x' * 137))
$r1L1 = @('プロジェクト liveness（日数は last_activity_at の投稿者申告値に依存）')
$r1L1Cost = $r1L1[0].Length + 1
$k = 0
while ($r1L1Cost -lt 400) {
    $room = 400 - $r1L1Cost - 1
    $line = ("p{0:d2} STALLED · stale " -f $k) + ('y' * [math]::Max(0, [math]::Min(80, $room - 18)))
    if ($line.Length -gt $room) { $line = $line.Substring(0, $room) }
    $r1L1 += $line; $r1L1Cost += $line.Length + 1; $k++
}
$r1Args = @{
    QuarantineState = $r1Quar; EvaluatedState = $r1Starved; HeadsByProject = @{}; ControlByProject = @{}
    Now = $r1Now; LiveKeys = @($r1Starved.Keys); HumanParked = $r1Parked; PendingDecisionsState = $r1Pending
    ParkedPollErrors = @(); HealthWarning = '⚠ フル digest が 1 期間配送できていません（最後の成功 2026-11-30）'
    ProjectLivenessLines = (@($r1L0) + $r1L1)
}
$r1Unbounded = New-DailyDigest @r1Args -Budget 0
$r1Single = New-DailyDigest @r1Args -Budget $sPB
# Negative control, row side: one message's budget cannot carry the 12-01 rows — identifiers are
# lost to section omission. (The oversized-payload side, fixed lines over the budget, is the
# separate control in (e): the old single-message render must exceed the budget there.)
$r1SingleMissing = @(@($r1Parked | ForEach-Object { $_.key }) + @($r1Starved.Keys) + @($r1Quar.Keys) | Where-Object { -not $r1Single.Contains($_) })
CheckTrue "negative control: the 12-01 load rendered into ONE message's budget does not carry all 55 identifiers" `
    ($r1SingleMissing.Count -gt 0) "len=$($r1Single.Length) missing=$($r1SingleMissing.Count)"
$r1 = New-DailyDigestParts -Render { param([int]$b) New-DailyDigest @r1Args -Budget $b } -PartBudget $sPB -MaxParts $sMP
$r1Parts = @($r1.Split.Parts)
Write-Host ("  INFO  12-01 reproduction measured: -Budget 0 render = {0} chars; whole-body render = {1} chars (budget {2}); parts = {3} ({4}); renders = {5}" -f `
    $r1Unbounded.Length, $r1.Text.Length, $r1.RenderBudget, $r1Parts.Count, (($r1Parts | ForEach-Object { $_.Length }) -join '/'), $r1.Renders)
Test-SplitBounds -CaseName '12-01 reproduction' -Split $r1.Split -PartBudget $sPB -MaxParts $sMP
CheckTrue '12-01 reproduction — the unbounded render fits the whole-body budget (no section is cut)' ($r1Unbounded.Length -le $r1.RenderBudget) $r1Unbounded.Length
CheckTrue '12-01 reproduction — it does need more than one message' ($r1Parts.Count -gt 1) $r1Parts.Count
$r1All = $r1Parts -join "`n"
$r1Keys = @($r1Parked | ForEach-Object { $_.key }) + @($r1Starved.Keys) + @($r1Quar.Keys)
CheckTrue '12-01 reproduction — 55 identifiers in the fixture' ($r1Keys.Count -eq 55) $r1Keys.Count
$r1Missing = @($r1Keys | Where-Object { -not $r1All.Contains($_) })
CheckTrue '12-01 reproduction — every one of the 55 identifiers reaches some part' ($r1Missing.Count -eq 0) ($r1Missing -join ', ')
CheckTrue '12-01 reproduction — no section count-omission line (`+N 件（省略`)' (-not ($r1All -match '\+\d+ 件（省略')) ''
CheckTrue '12-01 reproduction — no message-cap omission line (`通の上限`)' (-not ($r1All -match '通の上限')) ''
CheckTrue '12-01 reproduction — Summon/⚠ preview line stays the first line of part 1' ($r1Parts[0].StartsWith('⚠ フル digest')) ($r1Parts[0] -split "`n")[0]
CheckTrue '12-01 reproduction — part 1 ends with the continuation count' ($r1Parts[0].EndsWith("（続き $($r1Parts.Count - 1) 通）")) ''
$hdrOk = $true
for ($i = 1; $i -lt $r1Parts.Count; $i++) {
    if (-not $r1Parts[$i].StartsWith("日次ダイジェスト 続き ($($i + 1)/$($r1Parts.Count))`n")) { $hdrOk = $false }
}
CheckTrue '12-01 reproduction — parts 2..m start with `日次ダイジェスト 続き (k/m)`' $hdrOk ''
$r1Body = Get-SplitBodyLines -Parts $r1Parts
CheckTrue '12-01 reproduction — the parts, splitter additions removed, are the rendered lines in order' `
    (($r1Body -join "`n") -eq $r1.Text) ''
# A Jev line (indented 4) stays in the same part as its row.
$jevOrphan = $false
foreach ($p in $r1Parts) { $pl = @($p -split "`n"); if ($pl.Count -gt 1 -and $pl[1].StartsWith('    Jev:')) { $jevOrphan = $true } }
CheckTrue '12-01 reproduction — no part opens on a Jev continuation line' (-not $jevOrphan) ''

# --- (b) a line longer than one message, first in part 1 and in the middle of a later part -------
$longLine = 'L' * 2500
$filler = @(); for ($i = 0; $i -lt 60; $i++) { $filler += ("  filler row {0:D2} " -f $i) + ('f' * 60) }
foreach ($case in @(
        @{ Name = 'long line first in part 1'; Text = (@($longLine) + $filler) -join "`n" },
        @{ Name = 'long line inside a later part'; Text = ($filler + @($longLine) + $filler) -join "`n" })) {
    $sp = $null; $threw = $null
    try { $sp = Split-DigestMessage -Text $case.Text -PartBudget $sPB -MaxParts $sMP } catch { $threw = $_.Exception.Message }
    CheckTrue "(b) $($case.Name) — no exception (no degraded fallback)" ($null -eq $threw) $threw
    if ($sp) {
        Test-SplitBounds -CaseName "(b) $($case.Name)" -Split $sp -PartBudget $sPB -MaxParts $sMP
        $cut = @((Get-SplitBodyLines -Parts $sp.Parts) | Where-Object { $_.StartsWith('LLLL') })
        CheckTrue "(b) $($case.Name) — the long line is cut to LineMax−1 chars + …" `
            ($cut.Count -eq 1 -and $cut[0].Length -eq $sp.LineMax -and $cut[0].EndsWith('…')) "len=$($cut[0].Length) lineMax=$($sp.LineMax)"
        Check "(b) $($case.Name) — Truncated count" 1 $sp.Truncated
    }
}

# --- (b') the long-line cut never splits a UTF-16 surrogate pair (PR #638 gate, round 1) -----------
# An emoji whose high surrogate sits exactly at the last kept code unit must not be cut in half:
# the cut backs up one unit, so the line becomes LineMax−2 chars + … and stays well-formed.
$emoji = [char]::ConvertFromUtf32(0x1F600)
$sFiller = @(); for ($i = 0; $i -lt 60; $i++) { $sFiller += ("  filler row {0:D2} " -f $i) + ('f' * 60) }
foreach ($case in @(@{ Name = 'first in part 1'; Pos = 'first' }, @{ Name = 'inside a later part'; Pos = 'mid' })) {
    $n = 1 + $sFiller.Count + $(if ($case.Pos -eq 'mid') { $sFiller.Count } else { 0 })
    $lm = (Get-DigestSplitGeometry -PartBudget $sPB -MaxParts $sMP -LineCount $n).BodyCap
    $emojiLine = ('E' * ($lm - 2)) + $emoji + ('t' * 400)
    CheckTrue "(b') $($case.Name) — fixture: the emoji's high surrogate is the last code unit a plain cut would keep" `
        ([char]::IsHighSurrogate($emojiLine[$lm - 2])) ''
    $txt = if ($case.Pos -eq 'first') { (@($emojiLine) + $sFiller) -join "`n" } else { ($sFiller + @($emojiLine) + $sFiller) -join "`n" }
    $sp = $null; $threw = $null
    try { $sp = Split-DigestMessage -Text $txt -PartBudget $sPB -MaxParts $sMP } catch { $threw = $_.Exception.Message }
    CheckTrue "(b') $($case.Name) — no exception" ($null -eq $threw) $threw
    if ($sp) {
        Check "(b') $($case.Name) — LineMax matches the fixture's geometry" $lm $sp.LineMax
        Test-SplitBounds -CaseName "(b') $($case.Name)" -Split $sp -PartBudget $sPB -MaxParts $sMP
        $lone = $false
        foreach ($p in @($sp.Parts)) {
            for ($i = 0; $i -lt $p.Length; $i++) {
                $hi = [char]::IsHighSurrogate($p[$i]); $lo = [char]::IsLowSurrogate($p[$i])
                if ($hi -and ($i + 1 -ge $p.Length -or -not [char]::IsLowSurrogate($p[$i + 1]))) { $lone = $true }
                if ($lo -and ($i -eq 0 -or -not [char]::IsHighSurrogate($p[$i - 1]))) { $lone = $true }
            }
        }
        CheckTrue "(b') $($case.Name) — no part carries a lone surrogate" (-not $lone) ''
        $cut = @((Get-SplitBodyLines -Parts $sp.Parts) | Where-Object { $_.StartsWith('EEEE') })
        CheckTrue "(b') $($case.Name) — the line is cut before the emoji: LineMax−2 chars + …" `
            ($cut.Count -eq 1 -and $cut[0] -eq (('E' * ($lm - 2)) + '…')) "len=$($cut[0].Length) lineMax=$lm"
    }
}

# --- (e) the fixed overhead alone exceeds the whole-body budget ----------------------------------
$fixedHeavy = @(); for ($i = 0; $i -lt 120; $i++) { $fixedHeavy += ("停止理由 {0:D3} " -f $i) + ('s' * 140) }
$eArgs = @{ QuarantineState = $r1Quar; EvaluatedState = $r1Starved; HeadsByProject = @{}; ControlByProject = @{}
            Now = $r1Now; LiveKeys = @($r1Starved.Keys); HumanParked = $r1Parked; PendingDecisionsState = $r1Pending
            ParkedPollErrors = @(); StopClassLines = $fixedHeavy }
$e1 = New-DailyDigestParts -Render { param([int]$b) New-DailyDigest @eArgs -Budget $b } -PartBudget $sPB -MaxParts $sMP
$eSingle = New-DailyDigest @eArgs -Budget $sPB
CheckTrue "(e) negative control: the old single-message render of fixed lines over the budget exceeds $sPB (the 2067-char payload class that drew HTTP 400)" `
    ($eSingle.Length -gt $sPB) $eSingle.Length
CheckTrue '(e) fixture: the fixed lines alone exceed the whole-body budget' ((($fixedHeavy | Measure-Object -Property Length -Sum).Sum) -gt $e1.RenderBudget) ''
Test-SplitBounds -CaseName '(e) fixed overhead over the whole-body budget' -Split $e1.Split -PartBudget $sPB -MaxParts $sMP
$eLast = @($e1.Split.Parts)[-1]
CheckTrue '(e) the last part ends with the cap line naming K' ($eLast -match "\+$($e1.Split.Dropped) 行省略（$sMP 通の上限）$") ($eLast -split "`n")[-1]
$eBody = Get-SplitBodyLines -Parts $e1.Split.Parts
$eTotal = @($e1.Text -split "`n").Count
Check '(e) K is exactly the rendered lines that no part carries' ($eTotal - $eBody.Count) $e1.Split.Dropped
CheckTrue '(e) the carried lines are a prefix of the rendered lines' ((@($e1.Text -split "`n")[0..($eBody.Count - 1)] -join "`n") -eq ($eBody -join "`n")) ''

# --- split invariants over random input ------------------------------------------------------------
$rng = [System.Random]::new(10537)
$randOk = $true; $randDetail = ''
for ($t = 0; $t -lt 200; $t++) {
    $n = $rng.Next(0, 400)
    $ls = @(); for ($i = 0; $i -lt $n; $i++) {
        $ind = @('', '  ', '    ')[$rng.Next(0, 3)]
        $len = if ($rng.Next(0, 50) -eq 0) { $rng.Next(1900, 3000) } else { $rng.Next(0, 230) }
        $ls += $ind + ('r' * $len)
    }
    $mp = $rng.Next(1, 8)
    try {
        $sp = Split-DigestMessage -Text ($ls -join "`n") -PartBudget $sPB -MaxParts $mp
        $pp = @($sp.Parts)
        if ($pp.Count -gt $mp -or @($pp | Where-Object { $_.Length -gt $sPB }).Count -gt 0) { $randOk = $false; $randDetail = "trial $t parts=$($pp.Count) mp=$mp" }
        if ($sp.Dropped -eq 0 -and ((Get-SplitBodyLines -Parts $pp).Count -ne [math]::Max(1, $n))) { $randOk = $false; $randDetail = "trial $t lost lines without a cap" }
    }
    catch { $randOk = $false; $randDetail = "trial $t threw: $($_.Exception.Message)" }
}
CheckTrue 'split invariants — 200 random inputs: <= MaxParts parts, every part <= budget, no silent line loss' $randOk $randDetail
$one = Split-DigestMessage -Text 'short digest' -PartBudget $sPB -MaxParts $sMP
CheckTrue 'split — a digest that fits one message is sent unchanged, no header or tail' (@($one.Parts).Count -eq 1 -and $one.Parts[0] -eq 'short digest') ($one.Parts -join '|')

# --- (c) / (c') / (d) delivery: what is sent, in what order, and what the result says -----------------
$okR = @{ status = 'sent'; class = 'ok'; http_status = 204; error = $null }
$r400 = @{ status = 'failed'; class = 'deterministic-payload'; http_status = 400; error = 'HTTP 400' }
$r503 = @{ status = 'failed'; class = 'transient'; http_status = 503; error = 'HTTP 503' }
function Invoke-DeliveryCase {
    param([string[]]$Parts, [string[]]$Liveness = @(), [hashtable]$Responses = @{}, $PreSendFailure = $null)
    $script:dvSent = @()
    $send = { param($m) $script:dvSent += , $m; if ($script:dvResponses.ContainsKey($m)) { return $script:dvResponses[$m] }; return $script:dvOk }
    $script:dvResponses = $Responses; $script:dvOk = $okR
    return Invoke-DigestDelivery -Parts $Parts -LivenessFollowUps $Liveness -DegradedMessage 'DEGRADED' `
        -Send $send -Pause { } -PreSendFailure $PreSendFailure
}
$dParts = @('P1', 'P2', 'P3')
$dLiv = @('L1', 'L2')
# (d) order
$d = Invoke-DeliveryCase -Parts $dParts -Liveness $dLiv
Check '(d) send order is body 1..m, then the liveness follow-ups' 'P1,P2,P3,L1,L2' ($script:dvSent -join ',')
CheckTrue '(d) all landed → full success' (Test-DigestFullSuccess -Result $d.Result) $d.Result['status']
# (c) part 1 400 → degraded fallback; no part 2..m and no liveness follow-up; ⚠ stays (not a full success)
$c = Invoke-DeliveryCase -Parts $dParts -Liveness $dLiv -Responses @{ 'P1' = $r400 }
Check "(c') part 1 400 → only part 1 and the degraded fallback are POSTed" 'P1,DEGRADED' ($script:dvSent -join ',')
Check "(c') part 1 400 → result degraded/ok" 'degraded/ok' "$($c.Result['status'])/$($c.Result['class'])"
CheckTrue "(c') part 1 400 → not a full success (last_full_success_period does not advance)" (-not (Test-DigestFullSuccess -Result $c.Result)) ''
CheckTrue "(c') part 1 400 → cadence advances (no resend this period)" (Test-DigestDelivered -Result $c.Result) ''
Check "(c') part 1 400 → the original part-1 failure is kept" 'deterministic-payload' $c.FullResult['class']
# (c) part 2 400 / 503 → degraded/ok, the rest not sent, cadence advances, ⚠ stays
foreach ($bad in @(@{ N = '400'; R = $r400 }, @{ N = '503'; R = $r503 })) {
    $c2 = Invoke-DeliveryCase -Parts $dParts -Liveness $dLiv -Responses @{ 'P2' = $bad.R }
    Check "(c) part 2 $($bad.N) → stops at the failed part" 'P1,P2' ($script:dvSent -join ',')
    Check "(c) part 2 $($bad.N) → result degraded/ok" 'degraded/ok' "$($c2.Result['status'])/$($c2.Result['class'])"
    CheckTrue "(c) part 2 $($bad.N) → not a full success" (-not (Test-DigestFullSuccess -Result $c2.Result)) ''
    CheckTrue "(c) part 2 $($bad.N) → cadence advances" (Test-DigestDelivered -Result $c2.Result) ''
    CheckTrue "(c) part 2 $($bad.N) → the error names 本文 2/3" ($c2.Result['error'] -match '本文 2/3') $c2.Result['error']
}
# liveness follow-up failure is still reported the R-12 way
$c3 = Invoke-DeliveryCase -Parts @('P1') -Liveness $dLiv -Responses @{ 'L1' = $r503 }
Check 'liveness follow-up 503 → degraded/ok' 'degraded/ok' "$($c3.Result['status'])/$($c3.Result['class'])"
CheckTrue 'liveness follow-up 503 → the error names liveness 1/2' ($c3.Result['error'] -match 'liveness 1/2') $c3.Result['error']
# a split that threw → degraded fallback, nothing of the body POSTed
$c4 = Invoke-DeliveryCase -Parts @('') -Liveness $dLiv -PreSendFailure @{ status = 'failed'; class = 'deterministic-payload'; http_status = 0; error = 'digest split failed: x' }
Check 'split failure → only the degraded fallback is POSTed' 'DEGRADED' ($script:dvSent -join ',')
Check 'split failure → degraded/ok' 'degraded/ok' "$($c4.Result['status'])/$($c4.Result['class'])"
# end-to-end on the 12-01 load: every part POSTed, then nothing else
$c5 = Invoke-DeliveryCase -Parts $r1Parts
CheckTrue '12-01 reproduction delivered — every part POSTed in order, full success' `
    ((($script:dvSent -join "`u{1}") -eq ($r1Parts -join "`u{1}")) -and (Test-DigestFullSuccess -Result $c5.Result)) $script:dvSent.Count
CheckTrue '12-01 reproduction delivered — no POST exceeds the Discord content limit' (@($script:dvSent | Where-Object { $_.Length -gt 2000 }).Count -eq 0) ''

if ($script:failures -gt 0) {
    Write-Host ""
    Write-Host "sweep digest: $script:failures check(s) FAILED"
    exit 1
}
Write-Host ""
Write-Host "sweep digest: all checks passed"
