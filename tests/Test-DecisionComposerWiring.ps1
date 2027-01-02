# Regression guard for the T-decision-request-composer S2 wiring in
# deploy/run-conductor-scheduled.ps1. Same lift-from-AST pattern as
# Test-SweepHeadCache.ps1 (dot-sourcing would launch the sweep).
#
# Coverage:
#   * I-3 (A-3) — Get-DecisionEnvelope invokes the CLI exactly once per (Key, Signature).
#                 The second call with the same signature reuses the cached envelope, and no
#                 shell-out fires. Different signatures re-invoke.
#   * I-2 (A-2) — a broken composer (Invoke-ComposerCli returns { ok=$false }) leaves the cache
#                 untouched AND makes Format-DecisionMessage return $null, so the caller uses the
#                 raw ping. The wrapper's own call site substitutes RawFallback when the enriched
#                 message is $null — the branch below verifies that shape.
#   * Format-DecisionMessage — the D-9 truncation ladder drops slices in reverse priority order,
#                 the D-29 dashboard link is never dropped (or the function bails out entirely to
#                 the raw ping), and the header is emitted with escaped project + thread id.
#   * New-ComposerInputJson — round-trips through ConvertFrom-Json with the CLI's expected shape,
#                 including schema_version = 1, tail_requested and total_messages.

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1'
if (-not (Test-Path -LiteralPath $sweepScript)) { throw "sweep script not found: $sweepScript" }

$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) {
    $parseErrors | ForEach-Object { Write-Host "PARSE ERROR line $($_.Extent.StartLineNumber): $($_.Message)" }
    throw 'deploy/run-conductor-scheduled.ps1 does not parse'
}

# Silence the wrapper's own Write-Log so the test output stays readable.
function Write-Log { param([string]$Message) }
# Confirm-LogWorthKeeping is called by the material-push branches to flush the buffered log; the
# wrapper's real implementation touches module-scope state we do not lift. A no-op keeps the
# lifted functions callable without dragging in the whole logging module.
function Confirm-LogWorthKeeping { }

# The wrapper dot-sources deploy/lib/StopReason.ps1 at load time — Format-DecisionMessage calls
# New-NotificationHeader from that file. Pull it in here BEFORE we AST-lift the wrapper's
# functions so the lifted body's call resolves. Safe to dot-source directly: the lib is pure
# functions, no side effects (unlike run-conductor-scheduled.ps1 itself).
$stopReasonLib = Join-Path $repoRoot 'deploy/lib/StopReason.ps1'
if (-not (Test-Path -LiteralPath $stopReasonLib)) { throw "StopReason lib not found: $stopReasonLib" }
. $stopReasonLib
# Get-JsonState now lives in deploy/lib/Lease.ps1 (msg-2172 reader collapse). Same discipline as
# StopReason.ps1: pure functions, no top-level side effects, safe to dot-source into the test.
$leaseLib = Join-Path $repoRoot 'deploy/lib/Lease.ps1'
if (-not (Test-Path -LiteralPath $leaseLib)) { throw "Lease lib not found: $leaseLib" }
. $leaseLib

# Bring in the exact functions the sweep uses. Dot-sourcing would launch the sweep; parsing the
# AST and invoking just the function definitions keeps this test hermetic.
$functions = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
$needed = @(
    'Get-CachedDecision',
    'Get-DecisionEnvelope',
    'Format-DecisionMessage',
    'New-ComposerInputJson',
    # Get-JsonState was previously listed here; the reader collapse (msg-2172) moved it into
    # deploy/lib/Lease.ps1, dot-sourced above. Lifting from the wrapper AST would now fail.
    'Save-JsonState',
    # S4 (D-32): the digest section renderer + a stub-able Invoke-ParkedHumansProbe wrapper so
    # the digest-side tests below never shell out to `uv run python scripts/parked_humans.py`.
    'New-DailyDigest',
    'Get-FingerprintHint',
    'Get-DerivedQuarantineState',
    'Format-DurationDigest', 'Get-ParkedRowTag',
    'ConvertTo-UtcInstant',
    # T-decision-material-push (msg-1445 §W-2 / §W-3): the material-push wiring.
    'Get-EnvelopeField',
    'New-DecisionLink',
    'New-MaterialUrl',
    'Get-ComposerReadHead',
    'Get-ParkedLaneFields',
    # magickit "判例による一次対応" §C: the human-stop carrier.
    'Get-HumanStopFields',
    'Get-RulesHashField',
    # T-material-put-sends-rules-list: the rules list carrier and the one-shot retry predicate.
    'ConvertFrom-RulesJson',
    'Get-RulesRejectionCode',
    # T-decision-material-carries-spawn-blocked: the spawn_blocked carrier.
    'Get-SpawnBlockedField',
    # 2e-2b-2: lifted so its output parsing is tested below; then replaced by a stub (the seam).
    'Get-JevMaterial',
    'Push-DecisionMaterial',
    # T-discretion-precedents-inject-into-role-turns PR-3: the switch, the precedents_hash carrier
    # and the operator-work PUT (its lookup is lifted, kept, then replaced by a stub like jev's).
    'Test-MaterialPutOperatorWork',
    'Get-PrecedentsHashField',
    'ConvertFrom-OperatorMaterialJson',
    'ConvertTo-SingleLogLine',
    'Get-OperatorWorkMaterial',
    'Push-OperatorWorkMaterial',
    'Test-NotificationSuppressed',
    'Send-NotificationIfChanged',
    # T-unified-stop-watchdog PR-2b: a machine-caused park goes through the stall-ledger switch.
    'Test-StallLedgerNotifies',
    'Send-StopNotificationIfChanged',
    'Test-MachineParkReason',
    'Send-HumanParkAlert',
    # T-composer-entrypoint-missing-drops-decision-cards D-1' / D-3.
    'Get-ComposerCliArguments',
    'Get-MaterialMissingWarningLine',
    'Set-MaterialMissing',
    'Clear-MaterialMissingIfAdvanced',
    'Invoke-MaterialMissingRetry',
    'Get-MaterialMissingDigestLines'
)
foreach ($name in $needed) {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
# The real Get-JevMaterial, kept before the stub below replaces it (2e-2b-2 tests at the end).
$script:realGetJevMaterial = ${function:Get-JevMaterial}
# PR-3: same for the operator-work lookup. The stub counts its calls, so the switch-off tests can
# pin that the lookup is never made.
$script:realGetOperatorWorkMaterial = ${function:Get-OperatorWorkMaterial}
$script:opLookupCalls = 0
$script:opLookupReturn = @{ fields = $null; skip = 'stub: not set'; error = $null }
function Get-OperatorWorkMaterial {
    param([string]$Project, [string]$ThreadId)
    $script:opLookupCalls++
    return $script:opLookupReturn
}
# Every test below runs with the PR-3 switch OFF unless it turns it on itself.
$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = $null

# The wrapper's Invoke-ComposerCli is what we override for A-2 / A-3 without ever running uv.
# The counter records how many times the composer was actually shelled out to.
# S3: also records the TailCount so we can assert Get-DecisionEnvelope passes it correctly
# when the backend is claude-code (D-38 pipe).
$script:composerCallCount = 0
$script:composerReturn = $null
$script:composerLastCall = $null
function Invoke-ComposerCli {
    param([string]$InputJson, [string]$Backend, [string]$Identity, [int]$TimeoutSeconds, [int]$TailCount = 0)
    $script:composerCallCount++
    $script:composerLastCall = @{
        InputJson = $InputJson
        Backend = $Backend
        Identity = $Identity
        TimeoutSeconds = $TimeoutSeconds
        TailCount = $TailCount
    }
    return $script:composerReturn
}

# The wrapper's globals the functions read. Only the ones the tested functions actually touch —
# a full sweep would need the whole world, but these three suffice here.
$script:DecisionComposerBackend = 'stub'
$script:DecisionComposerIdentity = 'Composer'
$script:DecisionComposerTimeoutSeconds = 5
$script:DecisionComposerTailLimit = 5
$script:DecisionMessageDiscordBudget = 1950
$script:DecisionDashboardBaseUrl = 'https://example.invalid'

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) {
        Write-Host ('  PASS  {0}' -f $Name)
    }
    else {
        $script:failures++
        Write-Host ('  FAIL  {0} — expected [{1}], got [{2}]' -f $Name, $Expected, $Actual)
    }
}
function CheckTrue {
    param([string]$Name, [bool]$Actual, [string]$Detail = '')
    if ($Actual) { Write-Host ('  PASS  {0}' -f $Name); return }
    $script:failures++
    Write-Host ('  FAIL  {0}{1}' -f $Name, $(if ($Detail) { " — $Detail" } else { '' }))
}

# --- New-ComposerInputJson ---------------------------------------------------------------------
Write-Host 'New-ComposerInputJson — round-trips through ConvertFrom-Json with the CLI shape'
$sampleJson = New-ComposerInputJson `
    -Project 'p1' -ThreadId 'T-a' -LastMsgId 'msg-1' `
    -StopReason 'human' -Rounds 3 -ThreadTitle 'title' `
    -TailRequested 5 -TotalMessages 45 -Tail @()
$sample = $sampleJson | ConvertFrom-Json
Check 'schema_version' 1 $sample.schema_version
Check 'project' 'p1' $sample.project
Check 'thread_id' 'T-a' $sample.thread_id
Check 'last_msg_id' 'msg-1' $sample.last_msg_id
Check 'stop_reason' 'human' $sample.stop_reason
Check 'rounds' 3 $sample.rounds
Check 'tail_requested' 5 $sample.tail_requested
Check 'total_messages' 45 $sample.total_messages
CheckTrue 'tail is an array' ($sample.tail -is [array] -or $null -eq $sample.tail)

# --- I-3 / A-3: composer runs at most once per signature ---------------------------------------
Write-Host ''
Write-Host 'Get-DecisionEnvelope — same signature reuses the cache, no second CLI call (A-3 / I-3)'
$state = @{}
$script:composerCallCount = 0
$fakeOkEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-1'
    output          = [PSCustomObject]@{
        question       = 'This is the question?'
        options        = @(
            [PSCustomObject]@{ id = 'A'; label = 'first'; gain = 'gg'; loss = 'll' }
        )
        recommendation = 'A'
        recommendation_reason = 'because'
        unknowns       = @('unk-1')
    }
}
$script:composerReturn = @{ ok = $true; envelope = $fakeOkEnvelope; error = $null }

$first = Get-DecisionEnvelope -State $state -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' `
    -Signature 'human:msg-1' -LastMsgId 'msg-1' -StopReason 'human' -Rounds 3
$second = Get-DecisionEnvelope -State $state -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' `
    -Signature 'human:msg-1' -LastMsgId 'msg-1' -StopReason 'human' -Rounds 3
Check 'exactly one CLI invocation across two same-signature reads' 1 $script:composerCallCount
CheckTrue 'first returns the composer envelope' ($null -ne $first) 'null returned on first call'
CheckTrue 'second returns the cached envelope' ($null -ne $second) 'null returned on second call'
CheckTrue 'row is written to state' ($state.ContainsKey('p/T-a')) 'no cache row was written'
Check 'row signature matches the composer input' 'human:msg-1' $state['p/T-a'].signature

Write-Host 'Get-DecisionEnvelope — a different signature RE-INVOKES the composer'
$script:composerCallCount = 0
$fakeOkEnvelope2 = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-2'
    output          = [PSCustomObject]@{
        question              = 'New question?'
        options               = @()
        recommendation        = $null
        recommendation_reason = $null
        unknowns              = @()
    }
}
$script:composerReturn = @{ ok = $true; envelope = $fakeOkEnvelope2; error = $null }
$third = Get-DecisionEnvelope -State $state -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' `
    -Signature 'human:msg-2' -LastMsgId 'msg-2' -StopReason 'human' -Rounds 4
Check 'one CLI invocation on a fresh signature' 1 $script:composerCallCount
Check 'cache advanced to new signature' 'human:msg-2' $state['p/T-a'].signature
CheckTrue 'third returns the new envelope' ($null -ne $third) 'null returned on new-signature call'

# --- I-2 / A-2: broken composer does NOT poison the cache, and Format returns null -------------
Write-Host ''
Write-Host 'Get-DecisionEnvelope — a failed composer returns $null and does NOT cache (I-2)'
$state = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $false; envelope = $null; error = 'simulated failure' }
$fail = Get-DecisionEnvelope -State $state -Key 'p/T-a' -Project 'p' -ThreadId 'T-a' `
    -Signature 'human:msg-1' -LastMsgId 'msg-1' -StopReason 'human' -Rounds 3
Check 'CLI was called' 1 $script:composerCallCount
CheckTrue 'null envelope on failure' ($null -eq $fail) 'a non-null envelope leaked out of a failed composer'
CheckTrue 'no cache row on failure' (-not $state.ContainsKey('p/T-a')) 'the cache was polluted with a failed row'

Write-Host 'Format-DecisionMessage — a null envelope returns $null so the caller falls back to raw ping'
$formatted = Format-DecisionMessage -Project 'p' -ThreadId 'T-a' `
    -StopReason 'human' -Rounds 3 -LastMsgId 'msg-1' `
    -RawFallback 'raw ping' -Envelope $null
CheckTrue 'null envelope -> null message' ($null -eq $formatted)

Write-Host 'Format-DecisionMessage — a non-ok envelope returns $null too (I-2 at the format layer)'
$errorEnvelope = [PSCustomObject]@{ composer_status = 'error'; output = $null; error = 'CLI timeout' }
$formatted = Format-DecisionMessage -Project 'p' -ThreadId 'T-a' `
    -StopReason 'human' -Rounds 3 -LastMsgId 'msg-1' `
    -RawFallback 'raw ping' -Envelope $errorEnvelope
CheckTrue 'non-ok envelope -> null message' ($null -eq $formatted)

# --- Format-DecisionMessage: link + header + question ------------------------------------------
Write-Host ''
Write-Host 'Format-DecisionMessage — header, dashboard link, question, options all render'
$rendered = Format-DecisionMessage -Project 'p1' -ThreadId 'T-slope' `
    -StopReason 'human' -Rounds 3 -LastMsgId 'msg-999' `
    -RawFallback 'raw ping' -Envelope $fakeOkEnvelope
CheckTrue 'header names the thread' ($rendered -match 'T-slope') $rendered
CheckTrue 'header names the project' ($rendered -match 'p1') $rendered
CheckTrue 'dashboard link is present (D-29)' ($rendered -match 'https://example.invalid/dashboard/decisions/p1/T-slope') $rendered
CheckTrue 'question is present' ($rendered -match 'This is the question') $rendered
CheckTrue 'option label renders' ($rendered -match 'A: first') $rendered
CheckTrue 'gain / loss render' (($rendered -match 'A 得') -and ($rendered -match 'A 失')) $rendered
CheckTrue 'recommendation renders' ($rendered -match '推奨: A') $rendered
CheckTrue 'unknowns render' ($rendered -match 'unk-1') $rendered
CheckTrue 'no tail marker on the roomy path' (-not ($rendered -match '詳細は chatroom')) 'the ladder dropped a slice unnecessarily'

# --- Format-DecisionMessage: truncation ladder --------------------------------------------------
Write-Host ''
Write-Host 'Format-DecisionMessage — truncation ladder drops slices in reverse priority order'
# Build an envelope where every slice is 400 chars, forcing the ladder to drop from the tail (D-9).
$bigChunk = 'x' * 400
$bulkyEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    output          = [PSCustomObject]@{
        question       = "Q $bigChunk"
        options        = @(
            [PSCustomObject]@{ id = 'A'; label = "L $bigChunk"; gain = "G $bigChunk"; loss = "X $bigChunk" }
        )
        recommendation = 'A'
        recommendation_reason = "R $bigChunk"
        unknowns       = @("U1 $bigChunk", "U2 $bigChunk")
    }
}
$tight = Format-DecisionMessage -Project 'p' -ThreadId 'T-a' `
    -StopReason 'human' -Rounds 3 -LastMsgId 'msg-1' `
    -RawFallback 'raw ping' -Envelope $bulkyEnvelope -Budget 800
CheckTrue 'body fits within budget' ($tight.Length -le 800) "length=$($tight.Length)"
CheckTrue 'header and link always survive (D-29)' `
    (($tight -match 'T-a') -and ($tight -match 'https://example.invalid/dashboard/decisions/p/T-a')) $tight
CheckTrue 'a truncation marker is present when a slice was dropped' ($tight -match '詳細は chatroom') $tight
CheckTrue 'higher-priority slices ("question") drop LAST — none of R/L/U/G should appear before question does' `
    ($tight -notmatch "U2 xxxx") "budget of 800 could not fit the unknowns tail"

# --- Get-CachedDecision: legacy / duck-typed cache rows ----------------------------------------
Write-Host ''
Write-Host 'Get-CachedDecision — duck-types PSCustomObject rows (JSON round-trip shape)'
$state = @{}
$state['p/T-a'] = [PSCustomObject]@{
    signature = 'human:msg-1'
    envelope  = [PSCustomObject]@{ composer_status = 'ok'; output = [PSCustomObject]@{ question = 'q' } }
    cached_at = '2026-08-21T09:22:00Z'
}
$env = Get-CachedDecision -State $state -Key 'p/T-a' -Signature 'human:msg-1'
CheckTrue 'PSCustomObject cache hit' ($null -ne $env)
$env = Get-CachedDecision -State $state -Key 'p/T-a' -Signature 'human:msg-2'
CheckTrue 'signature mismatch is a miss' ($null -eq $env)
$env = Get-CachedDecision -State $state -Key 'not-there' -Signature 'human:msg-1'
CheckTrue 'absent key is a miss' ($null -eq $env)

# ===============================================================================================
# S3 (D-38): --tail N is passed to Invoke-ComposerCli only when the backend fetches tail
# ===============================================================================================
#
# Coverage:
#   * claude-code backend → -TailCount = $DecisionComposerTailLimit (5)
#   * stub backend        → -TailCount = 0 (unchanged S2 behaviour, payload tail is what CLI sees)
#
# Rationale: D-38 says "tail は Python 側で取り、子には文字列として渡す" — the tail-fetch is the
# CLI's job, but the WRAPPER decides whether the current backend wants a fetch. Only claude-code
# does today; a future backend that wants a fetch adds itself to the branch in Get-DecisionEnvelope.

Write-Host ''
Write-Host 'Get-DecisionEnvelope — S3 (D-38): claude-code backend triggers --tail passthrough'
$state = @{}
$script:composerCallCount = 0
$script:composerLastCall = $null
$script:composerReturn = @{ ok = $true; envelope = $fakeOkEnvelope; error = $null }
$script:DecisionComposerBackend = 'claude-code'
$null = Get-DecisionEnvelope -State $state -Key 'p/T-s3-a' -Project 'p' -ThreadId 'T-s3-a' `
    -Signature 'human:msg-1' -LastMsgId 'msg-1' -StopReason 'human' -Rounds 3
Check 'claude-code TailCount == DecisionComposerTailLimit (5)' 5 $script:composerLastCall.TailCount
Check 'claude-code backend name is passed through' 'claude-code' $script:composerLastCall.Backend

Write-Host 'Get-DecisionEnvelope — S3: stub backend keeps -TailCount = 0 (S2 backward-compat)'
$state = @{}
$script:composerCallCount = 0
$script:composerLastCall = $null
$script:composerReturn = @{ ok = $true; envelope = $fakeOkEnvelope; error = $null }
$script:DecisionComposerBackend = 'stub'
$null = Get-DecisionEnvelope -State $state -Key 'p/T-s3-b' -Project 'p' -ThreadId 'T-s3-b' `
    -Signature 'human:msg-1' -LastMsgId 'msg-1' -StopReason 'human' -Rounds 3
Check 'stub TailCount == 0' 0 $script:composerLastCall.TailCount

# Restore for the S4 tests below.
$script:DecisionComposerBackend = 'stub'

# ===============================================================================================
# S4 (D-32): 判断待ち digest section
# ===============================================================================================
#
# Coverage:
#   * A-4          — the section is emitted at N=0 (silent-day contract) and at N>0.
#   * A-14         — a wiped composed-question cache leaves the row + count intact and only
#                    degrades the enrichment to the "(問い未生成)" placeholder.
#   * Enrichment   — a cache row with a matching signature ("human:<head>") folds the composer's
#                    question into the row (truncated to 80 chars, newlines flattened).
#   * Signature    — a cache row whose signature does NOT match the parked head degrades to the
#     strictness    placeholder (S2 A-3's "one CLI call per signature" contract is what makes this
#                    safe — an older signature is stale, not a match).
#   * Fetch errors — a non-empty $ParkedPollErrors renders as "取得失敗: N 件" so an outage is
#                    visible under the section (I-2 "黙って劣化しない"), and the section itself
#                    never disappears.

# $script:StarvedThreshold is read by New-DailyDigest indirectly via Get-StarvedKeys. Set it here
# so the digest can render a starvation section (no live keys, so it will be 0 件 anyway).
$script:StarvedThreshold = [TimeSpan]::FromHours(24)

$script:nowUtc = [DateTime]::Parse('2026-08-21T02:00:00Z', $null, [System.Globalization.DateTimeStyles]::AssumeUniversal -bor [System.Globalization.DateTimeStyles]::AdjustToUniversal)

function Get-DigestSection {
    param([string]$Digest, [string]$Header)
    # A digest section starts with a header line ("判断待ち: N 件") and runs to the next blank
    # line. Used by the tests below so they read only the relevant slice, not the whole message.
    $lines = $Digest -split "`n"
    $out = @()
    $inSection = $false
    foreach ($ln in $lines) {
        if ($ln -like "$Header*") { $inSection = $true; $out += $ln; continue }
        if ($inSection) {
            if ($ln -eq '' -or $ln -match '^[^\s]') {
                if ($ln -eq '') { break }
                # Next section header — end of ours.
                if ($ln -notlike '  *') { break }
            }
            $out += $ln
        }
    }
    return ($out -join "`n")
}

# --- A-4: 0 件 still emits the section ---------------------------------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — 判断待ち: 0 件 still emits the section (A-4)'
$digest0 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked @() -PendingDecisionsState @{} -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest0 -Header '判断待ち:'
CheckTrue '判断待ち header present at 0 件' ($section -match '判断待ち: 0 件') $section
CheckTrue '該当なし marker present at 0 件' ($section -match '該当なし') $section
CheckTrue 'no 取得失敗 line when there are no fetch errors' (-not ($section -match '取得失敗')) $section

# --- N>0 with no cache: (問い未生成) placeholder (A-14) ----------------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — 判断待ち: N>0 with an empty cache renders (問い未生成) placeholder (A-14)'
$parked1 = @(
    [PSCustomObject]@{ key = 'p/T-a'; project = 'p'; thread_id = 'T-a'; head_msg_id = 'msg-100' }
)
$digest1 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parked1 -PendingDecisionsState @{} -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest1 -Header '判断待ち:'
CheckTrue '判断待ち: 1 件 shown' ($section -match '判断待ち: 1 件') $section
CheckTrue 'row lists the key' ($section -match 'p/T-a') $section
CheckTrue 'row lists the head msg id' ($section -match '\[msg-100\]') $section
CheckTrue 'placeholder present when cache is empty' ($section -match '\(問い未生成\)') $section

# --- D7 (T-next-role-name-stands-down-to-human): lanes from scripts/parked_humans.py -----------
Write-Host ''
Write-Host 'New-DailyDigest — operator work / misroute are counted apart from decisions and labelled'
$parkedLanes = @(
    [PSCustomObject]@{ key = 'p/T-d'; project = 'p'; thread_id = 'T-d'; head_msg_id = 'msg-1'; lane = 'decision'; operator_task = ''; protocol_violation = $false }
    [PSCustomObject]@{ key = 'p/T-o'; project = 'p'; thread_id = 'T-o'; head_msg_id = 'msg-2'; lane = 'operator_work'; operator_task = 'install the pre-commit hook'; protocol_violation = $false }
    [PSCustomObject]@{ key = 'p/T-m'; project = 'p'; thread_id = 'T-m'; head_msg_id = 'msg-3'; lane = 'misroute'; operator_task = ''; protocol_violation = $false }
    [PSCustomObject]@{ key = 'p/T-v'; project = 'p'; thread_id = 'T-v'; head_msg_id = 'msg-4'; lane = 'decision'; operator_task = ''; protocol_violation = $true }
)
$digestLanes = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parkedLanes -PendingDecisionsState @{} -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digestLanes -Header '判断待ち:'
CheckTrue 'header counts decisions only (2 of 4)' ($section -match '判断待ち: 2 件') $section
CheckTrue 'header names the operator / misroute counts' ($section -match 'operator 作業 1 件 / 宛先誤り 1 件') $section
CheckTrue 'operator row shows its task' ($section -match 'p/T-o.*\[operator 作業\] install the pre-commit hook') $section
CheckTrue 'misroute row is labelled' ($section -match 'p/T-m.*\[宛先誤り・再ルーティング待ち\]') $section
CheckTrue 'protocol-violation decision row is labelled and keeps its question slot' ($section -match 'p/T-v.*\[protocol 違反: Tier-C を operator に渡そうとした\].*\(問い未生成\)') $section

# --- N>0 with a matching cache row: question is enriched onto the row --------------------------
Write-Host ''
Write-Host 'New-DailyDigest — matching cache row folds the question snippet onto the row'
$cacheOk = @{}
$cacheOk['p/T-a'] = @{
    signature = 'human:msg-100'
    envelope  = [PSCustomObject]@{
        composer_status = 'ok'
        output          = [PSCustomObject]@{
            question = 'Should we adopt approach A or B?'
        }
    }
}
$digest2 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parked1 -PendingDecisionsState $cacheOk -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest2 -Header '判断待ち:'
CheckTrue 'question snippet renders on the row' ($section -match 'Should we adopt approach A or B') $section
CheckTrue 'no placeholder when the question was folded in' (-not ($section -match '\(問い未生成\)')) $section

# --- Signature strictness: mismatched signature degrades to the placeholder ---------------------
Write-Host ''
Write-Host 'New-DailyDigest — cache row for a DIFFERENT signature degrades to (問い未生成)'
$cacheStale = @{}
$cacheStale['p/T-a'] = @{
    signature = 'human:msg-99'    # stale — thread head has advanced to msg-100
    envelope  = [PSCustomObject]@{
        composer_status = 'ok'
        output          = [PSCustomObject]@{ question = 'STALE QUESTION' }
    }
}
$digest3 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parked1 -PendingDecisionsState $cacheStale -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest3 -Header '判断待ち:'
CheckTrue 'placeholder shown when cache row is stale (signature mismatch)' ($section -match '\(問い未生成\)') $section
CheckTrue 'stale question is NOT rendered onto the row' (-not ($section -match 'STALE QUESTION')) $section

# --- Enrichment is strict on composer_status too -----------------------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — a non-ok cache row (composer failed) does NOT enrich the row'
$cacheFail = @{}
$cacheFail['p/T-a'] = @{
    signature = 'human:msg-100'
    envelope  = [PSCustomObject]@{
        composer_status = 'error'
        output          = $null
        error           = 'CLI timeout'
    }
}
$digest4 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parked1 -PendingDecisionsState $cacheFail -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest4 -Header '判断待ち:'
CheckTrue 'placeholder shown when composer failed' ($section -match '\(問い未生成\)') $section
CheckTrue 'error text is NOT rendered on the row' (-not ($section -match 'CLI timeout')) $section

# --- Multi-line / very long question: flattened + truncated -----------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — a multi-line, long question is flattened and truncated at 80 chars'
$cacheLong = @{}
$cacheLong['p/T-a'] = @{
    signature = 'human:msg-100'
    envelope  = [PSCustomObject]@{
        composer_status = 'ok'
        output          = [PSCustomObject]@{ question = "line one`nline two`n$( 'x' * 200 )" }
    }
}
$digest5 = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parked1 -PendingDecisionsState $cacheLong -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digest5 -Header '判断待ち:'
CheckTrue 'multi-line question is flattened (no bare newlines inside the row snippet)' `
    ($section -notmatch "line one`nline two") $section
CheckTrue 'truncation marker (…) present on long question' ($section -match '…') $section

# --- Fetch-error surface: I-2 "黙って劣化しない" ------------------------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — fetch errors render as "取得失敗: N 件" under the section'
$errors = @(
    [PSCustomObject]@{ thread_id = 'T-b'; reason = 'chatroom_get_thread failed: connection refused' }
)
$digestErr = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked @() -PendingDecisionsState @{} -ParkedPollErrors $errors
$section = Get-DigestSection -Digest $digestErr -Header '判断待ち:'
CheckTrue 'section still present when the parked list is empty but there are errors' `
    ($section -match '判断待ち: 0 件') $section
CheckTrue '取得失敗: N 件 line is present' ($section -match '取得失敗: 1 件') $section
CheckTrue 'the failing thread id is listed' ($section -match 'T-b') $section
CheckTrue 'the failure reason is listed' ($section -match 'connection refused') $section

# --- Multiple parked entries: order + separate rows --------------------------------------------
Write-Host ''
Write-Host 'New-DailyDigest — multiple parked entries render as separate rows in input order'
$parkedMulti = @(
    [PSCustomObject]@{ key = 'p1/T-a'; project = 'p1'; thread_id = 'T-a'; head_msg_id = 'msg-1' }
    [PSCustomObject]@{ key = 'p2/T-b'; project = 'p2'; thread_id = 'T-b'; head_msg_id = 'msg-2' }
)
$digestMulti = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} `
    -HeadsByProject @{} -ControlByProject @{} -Now $script:nowUtc -LiveKeys @() `
    -HumanParked $parkedMulti -PendingDecisionsState @{} -ParkedPollErrors @()
$section = Get-DigestSection -Digest $digestMulti -Header '判断待ち:'
CheckTrue '判断待ち: 2 件 shown' ($section -match '判断待ち: 2 件') $section
CheckTrue 'first row present' ($section -match 'p1/T-a') $section
CheckTrue 'second row present' ($section -match 'p2/T-b') $section
CheckTrue 'input order preserved (p1 before p2)' `
    ($section.IndexOf('p1/T-a') -lt $section.IndexOf('p2/T-b')) $section

# ===============================================================================================
# T-decision-material-push (msg-1443 §3 / msg-1445 §W-2 / §W-3 / §5): material PUT is wired,
# ordered before the notification, fail-open, gated on the SAME dedup predicate, and shares
# {project}/{thread_id} with the human-facing link (I-17).
# ===============================================================================================
#
# Coverage (msg-1445 §5):
#   (a) order       — Push-DecisionMaterial is called BEFORE Send-Notification (D-34 ①→②)
#   (b) fail-open   — a throwing / 4xx / 5xx Invoke-MaterialPut leaves the notification body
#                     one-character-identical to the PUT-success body (D-34)
#   (c) gate same   — same-signature repeat tick fires neither PUT nor notification (DM-3)
#   (d) non-ok      — composer_status != "ok" skips the PUT; the raw ping still fires (DM-6)
#   (e) I-17        — the URL Invoke-MaterialPut receives shares {project}/{thread_id} with the
#                     link the notification body carries
#
# Auxiliary pins:
#   * head absent  — extras.head_msg_id_read missing => PUT is skipped (DM-4 / I-16)
#   * URL builders — New-DecisionLink and New-MaterialUrl share $DecisionDashboardBaseUrl and
#                    percent-encode the same way (I-17 at the layer below Format-DecisionMessage)
#   * Get-ComposerReadHead — duck-types both hashtable and PSCustomObject envelopes

Write-Host ''
Write-Host '--- T-decision-material-push ---'

# Fake seams. Both mirror the composer's { ok; ... } shape convention.
# The order log records the sequence of side-effecting calls so the "order" check is unambiguous
# even under a future refactor that changed the order without changing the count.
$script:materialCallCount = 0
$script:materialLastCall = $null
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }
$script:materialThrow = $null
$script:notificationCallCount = 0
$script:notificationLastMessage = $null
$script:callOrder = New-Object System.Collections.Generic.List[string]

function Invoke-MaterialPut {
    param([string]$Url, [string]$BodyJson, [int]$TimeoutSec = 10)
    $script:materialCallCount++
    $script:materialLastCall = @{ Url = $Url; BodyJson = $BodyJson; TimeoutSec = $TimeoutSec }
    $script:callOrder.Add('material')
    if ($script:materialThrow) { throw $script:materialThrow }
    return $script:materialReturn
}

# 2e-2b-2: the jev lookup seam. Default: no annotation for the head (what every test above the
# 2e-2b-2 section expects). The calls are recorded so the lookup's head can be pinned.
$script:jevReturn = @{ jev = $null; error = $null }
$script:jevCalls = New-Object System.Collections.Generic.List[object]
function Get-JevMaterial {
    param([string]$Project, [string]$ThreadId, [string]$HeadMsgId)
    $script:jevCalls.Add(@{ Project = $Project; ThreadId = $ThreadId; HeadMsgId = $HeadMsgId })
    return $script:jevReturn
}

function Send-Notification {
    param([string]$Message)
    $script:notificationCallCount++
    $script:notificationLastMessage = $Message
    $script:callOrder.Add('notification')
    # T-digest-exceeds-discord-limit-and-is-dropped D-5: post-refactor Send-Notification returns a
    # classified hashtable so Send-NotificationIfChanged can decide whether to record the
    # signature (deterministic-payload → skip). Stub returns the success shape.
    return @{ status = 'sent'; class = 'ok'; http_status = 200; error = $null }
}

function Reset-MaterialSpy {
    $script:materialCallCount = 0
    $script:materialLastCall = $null
    $script:materialThrow = $null
    $script:notificationCallCount = 0
    $script:notificationLastMessage = $null
    $script:callOrder.Clear()
}

# --- Get-EnvelopeField — duck-types every shape production or tests can build ------------------
# Regression pin for PR #171 pre-merge review: `.PSObject.Properties.Name` on a hashtable returns
# the hashtable OBJECT's properties (Count / Keys / …), NOT its stored keys. Any reader that
# forgot to branch on IDictionary would silently drop every material field for a hashtable
# envelope. Get-EnvelopeField is the one place that branch lives; every caller in
# Push-DecisionMaterial / Get-ComposerReadHead goes through it.
Write-Host 'Get-EnvelopeField — duck-types hashtable, ordered dict, and PSCustomObject'
$dictHash = @{ question = 'q?'; options = @(1, 2, 3) }
Check 'hashtable: existing key' 'q?' (Get-EnvelopeField -Object $dictHash -Name 'question')
CheckTrue 'hashtable: missing key -> $null' ($null -eq (Get-EnvelopeField -Object $dictHash -Name 'nope'))
Check 'hashtable: value that is a null still returned as null (absent-vs-null)' `
    3 ((Get-EnvelopeField -Object $dictHash -Name 'options').Count)

$dictOrdered = [ordered]@{ question = 'q?'; head_msg_id = 'msg-1' }
Check 'ordered dict: existing key' 'msg-1' (Get-EnvelopeField -Object $dictOrdered -Name 'head_msg_id')
CheckTrue 'ordered dict: missing key -> $null' ($null -eq (Get-EnvelopeField -Object $dictOrdered -Name 'nope'))

$pso = [PSCustomObject]@{ question = 'q?'; extras = [PSCustomObject]@{ head_msg_id_read = 'msg-42' } }
Check 'PSCustomObject: existing property' 'q?' (Get-EnvelopeField -Object $pso -Name 'question')
Check 'PSCustomObject: nested property (via caller)' 'msg-42' `
    (Get-EnvelopeField -Object (Get-EnvelopeField -Object $pso -Name 'extras') -Name 'head_msg_id_read')
CheckTrue 'null object -> $null (no crash)' ($null -eq (Get-EnvelopeField -Object $null -Name 'question'))

# The specific regression: a hashtable's `.PSObject.Properties.Name` includes Count / Keys / …
# NOT its stored keys. Get-EnvelopeField must NOT return anything for those.
CheckTrue 'hashtable: PSObject property name (Count) is NOT confused for a stored key' `
    ($null -eq (Get-EnvelopeField -Object $dictHash -Name 'Count'))
CheckTrue 'hashtable: PSObject property name (Keys) is NOT confused for a stored key' `
    ($null -eq (Get-EnvelopeField -Object $dictHash -Name 'Keys'))

# --- URL builders share base + encoding (I-17 pin below the caller layer) ----------------------
Write-Host ''
Write-Host 'New-DecisionLink / New-MaterialUrl — share base URL and percent-encoding'
$link = New-DecisionLink -Project 'p 1' -ThreadId 'T/a?x'
$mUrl = New-MaterialUrl -Project 'p 1' -ThreadId 'T/a?x'
CheckTrue 'link uses the dashboard base' ($link.StartsWith('https://example.invalid/dashboard/decisions/')) $link
CheckTrue 'material URL uses the dashboard base' ($mUrl.StartsWith('https://example.invalid/v1/decisions/')) $mUrl
CheckTrue 'link percent-encodes the project' ($link -match 'p%201') $link
CheckTrue 'material URL percent-encodes the project (same encoding as link)' ($mUrl -match 'p%201') $mUrl
CheckTrue 'link percent-encodes the thread id' ($link -match 'T%2Fa%3Fx') $link
CheckTrue 'material URL percent-encodes the thread id (same encoding as link)' ($mUrl -match 'T%2Fa%3Fx') $mUrl
CheckTrue 'material URL ends in /material' ($mUrl.EndsWith('/material')) $mUrl

# --- Get-ComposerReadHead — duck-types both shapes --------------------------------------------
Write-Host ''
Write-Host 'Get-ComposerReadHead — duck-types hashtable and PSCustomObject envelopes'
$envHash = @{ composer_status = 'ok'; extras = @{ head_msg_id_read = 'msg-9001' } }
Check 'hashtable envelope, hashtable extras' 'msg-9001' (Get-ComposerReadHead -Envelope $envHash)
$envPso = [PSCustomObject]@{
    composer_status = 'ok'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-9002' }
}
Check 'PSCustomObject envelope, PSCustomObject extras' 'msg-9002' (Get-ComposerReadHead -Envelope $envPso)
$envNoExtras = [PSCustomObject]@{ composer_status = 'ok' }
CheckTrue 'no extras -> $null' ($null -eq (Get-ComposerReadHead -Envelope $envNoExtras))
$envNoKey = [PSCustomObject]@{ composer_status = 'ok'; extras = [PSCustomObject]@{ tail_count = '3' } }
CheckTrue 'extras present but head_msg_id_read absent -> $null' ($null -eq (Get-ComposerReadHead -Envelope $envNoKey))
CheckTrue 'null envelope -> $null' ($null -eq (Get-ComposerReadHead -Envelope $null))

# --- Fixture: an ok envelope carrying a composer-read head ------------------------------------
$freshEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-1'
    extras          = [PSCustomObject]@{
        head_msg_id_read = 'msg-777'
        tail_count       = '3'
    }
    output          = [PSCustomObject]@{
        question              = 'Adopt A or B?'
        options               = @(
            [PSCustomObject]@{ id = 'A'; label = 'first'; gain = 'gg'; loss = 'll' }
        )
        recommendation        = 'A'
        recommendation_reason = 'because'
        unknowns              = @('unk-1')
    }
}

# ---------- (a) order: material PUT precedes the notification ---------------------------------
Write-Host ''
Write-Host '(a) Send-HumanParkAlert — material PUT is called BEFORE Send-Notification (D-34 order)'
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$script:DecisionComposerBackend = 'claude-code'
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-order' -Project 'p' -ThreadId 'T-order' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 `
    -RawFallback 'raw ping'
Check 'material PUT fired once' 1 $script:materialCallCount
Check 'notification fired once' 1 $script:notificationCallCount
CheckTrue 'material precedes notification in the call log' `
    (($script:callOrder.IndexOf('material')) -lt ($script:callOrder.IndexOf('notification'))) `
    ("callOrder=[" + ($script:callOrder -join ',') + "]")

# The body Push-DecisionMaterial sent includes the composer-read head (I-16 wire-side pin).
$sentBody = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'PUT body carries composer-read head_msg_id' 'msg-777' $sentBody.head_msg_id
Check 'PUT body carries the signature (magickit stores it opaquely)' 'human:msg-1' $sentBody.signature
Check 'PUT body carries composer_status=ok' 'ok' $sentBody.composer_status
Check 'PUT body carries the question' 'Adopt A or B?' $sentBody.question
# The reason is sent as its own field, NOT left for the receiver to split out of the
# signature -- magickit spec S5-decision-materials.md §1.1 forbids parsing that field.
Check 'PUT body carries the stop reason as its own field' 'human' $sentBody.stop_reason

# ---------- (a2) the stop reason travels, and an absent one is omitted ------------------------
Write-Host ''
Write-Host '(a2) Push-DecisionMaterial — stop_reason is carried per-reason, omitted when absent'
foreach ($reason in @('human', 'no_progress_to_human', 'round_cap', 'empty_thread')) {
    Reset-MaterialSpy
    $pending = @{}
    $notified = @{}
    $script:composerCallCount = 0
    $script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
    Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
        -Key "p/T-$reason" -Project 'p' -ThreadId "T-$reason" `
        -Signature "${reason}:msg-1" -LastMsgId 'msg-777' `
        -StopReason $reason -Rounds 3 -RawFallback 'raw ping'
    $b = $script:materialLastCall.BodyJson | ConvertFrom-Json
    # Every reason travels verbatim. The wrapper does not decide which ones are "interesting"
    # -- that is the reader's call, and a filter here would silently withhold a reason the
    # board is ready to show.
    Check "PUT body carries stop_reason=$reason" $reason $b.stop_reason
}

# Called directly rather than through Send-HumanParkAlert: the absent-reason case is about
# the PUT body alone, and routing it through the alert would also drive the notification
# header off a reason it never sees in production, testing two things at once.
Reset-MaterialSpy
Push-DecisionMaterial -NotifyState @{} -Key 'p/T-noreason' -Signature 'human:msg-1' `
    -Project 'p' -ThreadId 'T-noreason' -StopReason '' -Envelope $freshEnvelope | Out-Null
$bNone = $script:materialLastCall.BodyJson | ConvertFrom-Json
# Omitted, not sent as "". The receiver stores NULL and the card shows no reason, which is
# the truthful rendering of "we did not record one" -- an empty string would print as a
# reason whose name is blank.
CheckTrue 'an empty stop reason is omitted from the PUT body' `
    (-not ($bNone.PSObject.Properties.Name -contains 'stop_reason')) `
    ("keys=[" + (($bNone.PSObject.Properties.Name) -join ',') + "]")

# ---------- (a3) parked-lane fields (T-decision-material-parked-lane-push, Bohr msg-6236 §3/§6) --
# extras is dict[str, str] on the Python side, so protocol_violation arrives as the STRING
# "true"/"false". `[bool]"false"` is $true in PowerShell, so these pins hold the explicit mapping:
# "false" must reach the wire as the JSON literal false (key present, bool), not vanish and not
# flip to true. Both envelope shapes are driven: a freshly-written cache row is a hashtable, a
# re-read one is a PSCustomObject.
Write-Host ''
Write-Host '(a3) Push-DecisionMaterial — parked_lane / operator_task / protocol_violation on the PUT body'
function New-ParkedEnvelope {
    param([string]$Shape, [hashtable]$Parked)
    $extras = [ordered]@{ head_msg_id_read = 'msg-777'; tail_count = '3' }
    foreach ($k in $Parked.Keys) { $extras[$k] = $Parked[$k] }
    $output = @{ question = 'Adopt A or B?' }
    if ($Shape -eq 'hashtable') {
        return @{ composer_status = 'ok'; signature = 'human:msg-1'; extras = $extras; output = $output }
    }
    return [PSCustomObject]@{
        composer_status = 'ok'
        signature       = 'human:msg-1'
        extras          = [PSCustomObject]$extras
        output          = [PSCustomObject]$output
    }
}
function Invoke-ParkedPush {
    param($Envelope)
    Reset-MaterialSpy
    Push-DecisionMaterial -NotifyState @{} -Key 'p/T-parked' -Signature 'human:msg-1' `
        -Project 'p' -ThreadId 'T-parked' -StopReason 'human' -Envelope $Envelope | Out-Null
    return $script:materialLastCall.BodyJson
}
foreach ($shape in @('hashtable', 'pscustomobject')) {
    # "false" -> JSON false, key present, value a bool.
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ parked_lane = 'misroute'; protocol_violation = 'false' })
    CheckTrue "${shape}: protocol_violation=""false"" is sent as the JSON literal false" `
        ($json -match '"protocol_violation":false') $json
    $b = $json | ConvertFrom-Json
    CheckTrue "${shape}: protocol_violation key is present for ""false""" `
        ($b.PSObject.Properties.Name -contains 'protocol_violation') $json
    CheckTrue "${shape}: protocol_violation ""false"" is a bool `$false" `
        (($b.protocol_violation -is [bool]) -and ($b.protocol_violation -eq $false)) $json
    Check "${shape}: parked_lane is carried" 'misroute' $b.parked_lane
    CheckTrue "${shape}: no operator_task when extras has none" `
        (-not ($b.PSObject.Properties.Name -contains 'operator_task')) $json

    # "true" -> JSON true.
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ parked_lane = 'decision'; protocol_violation = 'true' })
    CheckTrue "${shape}: protocol_violation=""true"" is sent as the JSON literal true" `
        ($json -match '"protocol_violation":true') $json
    Check "${shape}: parked_lane=decision is carried" 'decision' ($json | ConvertFrom-Json).parked_lane

    # operator_task travels with the operator_work lane.
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{
            parked_lane = 'operator_work'; operator_task = 'run it by hand'; protocol_violation = 'false' })
    $b = $json | ConvertFrom-Json
    Check "${shape}: operator_task is carried" 'run it by hand' $b.operator_task
    Check "${shape}: parked_lane=operator_work is carried" 'operator_work' $b.parked_lane

    # Anything but "true"/"false" -> key absent (receiver NULL -> decision, the safe side).
    foreach ($bad in @('yes', '', 'True', '1', '0')) {
        $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ parked_lane = 'decision'; protocol_violation = $bad })
        CheckTrue "${shape}: protocol_violation=""$bad"" is NOT sent" `
            (-not (($json | ConvertFrom-Json).PSObject.Properties.Name -contains 'protocol_violation')) $json
    }

    # No parked keys at all (fetch failed / old cached envelope) -> none of the three is sent.
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{})
    $keys = ($json | ConvertFrom-Json).PSObject.Properties.Name
    foreach ($k in @('parked_lane', 'operator_task', 'protocol_violation')) {
        CheckTrue "${shape}: no extras key -> $k absent from the body" (-not ($keys -contains $k)) $json
    }
    # Empty strings are absence, too.
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ parked_lane = ''; operator_task = '' })
    $keys = ($json | ConvertFrom-Json).PSObject.Properties.Name
    CheckTrue "${shape}: empty parked_lane is not sent" (-not ($keys -contains 'parked_lane')) $json
    CheckTrue "${shape}: empty operator_task is not sent" (-not ($keys -contains 'operator_task')) $json
}

# The human stop of the head (cli.py `_human_stop_extras`; magickit "判例による一次対応" §C): the
# two keys are carried as strings when present and left out when absent or empty. Both envelope
# shapes are driven, as above.
Write-Host ''
Write-Host '(a3b) Push-DecisionMaterial — human_stop / human_stop_pr_ref on the PUT body'
foreach ($shape in @('hashtable', 'pscustomobject')) {
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{
            parked_lane = 'decision'; human_stop = 'already_reviewed'; human_stop_pr_ref = 'acme/widgets#7' })
    $b = $json | ConvertFrom-Json
    Check "${shape}: human_stop=already_reviewed is carried" 'already_reviewed' $b.human_stop
    Check "${shape}: human_stop_pr_ref is carried" 'acme/widgets#7' $b.human_stop_pr_ref

    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ human_stop = 'guard_i_redirect' })
    $b = $json | ConvertFrom-Json
    Check "${shape}: human_stop=guard_i_redirect is carried" 'guard_i_redirect' $b.human_stop
    CheckTrue "${shape}: no human_stop_pr_ref when extras has none" `
        (-not ($b.PSObject.Properties.Name -contains 'human_stop_pr_ref')) $json

    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{})
    $keys = ($json | ConvertFrom-Json).PSObject.Properties.Name
    foreach ($k in @('human_stop', 'human_stop_pr_ref')) {
        CheckTrue "${shape}: no extras key -> $k absent from the body" (-not ($keys -contains $k)) $json
    }
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ human_stop = ''; human_stop_pr_ref = '' })
    $keys = ($json | ConvertFrom-Json).PSObject.Properties.Name
    foreach ($k in @('human_stop', 'human_stop_pr_ref')) {
        CheckTrue "${shape}: empty $k is not sent" (-not ($keys -contains $k)) $json
    }
    # v0.3 D4: a null value is not sent either (neither empty string nor null reaches the body).
    $json = Invoke-ParkedPush (New-ParkedEnvelope $shape @{ human_stop = $null; human_stop_pr_ref = $null })
    $keys = ($json | ConvertFrom-Json).PSObject.Properties.Name
    foreach ($k in @('human_stop', 'human_stop_pr_ref')) {
        CheckTrue "${shape}: null $k is not sent" (-not ($keys -contains $k)) $json
    }
}

# --------- (b) fail-open: a throwing / 4xx / 5xx PUT does NOT change the notification --------
Write-Host ''
Write-Host '(b) Send-HumanParkAlert — a throwing PUT is fail-open: notification body unchanged'
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
# Baseline: capture the body the notification receives when the PUT succeeds.
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-ok' -Project 'p' -ThreadId 'T-ok' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
$msgWithOkPut = $script:notificationLastMessage

Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$script:materialThrow = 'simulated tls handshake failure'
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-throw' -Project 'p' -ThreadId 'T-throw' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
Check 'throwing PUT: notification still fired exactly once' 1 $script:notificationCallCount

Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$script:materialReturn = @{ ok = $false; status = 500; body = 'server exploded'; elapsed_ms = 12; error = 'HTTP 500' }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-500' -Project 'p' -ThreadId 'T-500' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
Check '500 PUT: notification still fired exactly once' 1 $script:notificationCallCount
# The body is scoped by {ThreadId}/{Project} in Format-DecisionMessage, so a comparison against
# the baseline needs to be per-thread; compare by replacing the thread id in the failing body
# with the OK's thread id so the only difference should be the enrichment (which is 0).
$normalizedFailBody = ($script:notificationLastMessage `
    -replace 'T-500', 'T-ok' `
    -replace [regex]::Escape('/T-500'), '/T-ok')
# D-3 amends D-34 on exactly one point: a PUT that did not land puts a ⚠ line on TOP of the same
# body. Everything below that line is still character-identical to the OK-PUT baseline.
$failLines = $normalizedFailBody -split "`n", 2
Check 'fail-open: a failed PUT prepends the D-3 warning line' `
    (Get-MaterialMissingWarningLine -Reason 'put_http_500') $failLines[0]
CheckTrue 'fail-open: below the warning, the body is character-identical to the OK-PUT baseline' `
    ($failLines[1] -eq $msgWithOkPut) `
    ("ok=[$msgWithOkPut] fail=[$($failLines[1])]")

# Reset the fake back to success for the tests below.
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }

# ---------- (c) gate: same-signature repeat tick fires neither PUT nor notification -----------
Write-Host ''
Write-Host '(c) Send-HumanParkAlert — same signature: neither PUT nor notification (DM-3)'
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-gate' -Project 'p' -ThreadId 'T-gate' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
Check 'first tick: PUT fired once' 1 $script:materialCallCount
Check 'first tick: notification fired once' 1 $script:notificationCallCount

# Same signature, second tick.
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-gate' -Project 'p' -ThreadId 'T-gate' `
    -Signature 'human:msg-1' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
Check 'second same-signature tick: PUT count STILL 1 (DM-3 gate held)' 1 $script:materialCallCount
Check 'second same-signature tick: notification count STILL 1' 1 $script:notificationCallCount

# ---------- (d) non-ok composer_status: PUT skipped, notification fires -----------------------
Write-Host ''
Write-Host '(d) Send-HumanParkAlert — composer_status != "ok" skips PUT; raw ping fires (DM-6)'
$errorEnvelope = [PSCustomObject]@{
    composer_status = 'error'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-777' }
    output          = $null
    error           = 'simulated composer timeout'
}
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $errorEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-nonok' -Project 'p' -ThreadId 'T-nonok' `
    -Signature 'human:msg-2' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 4 -RawFallback 'raw ping for T-nonok'
Check 'non-ok envelope: PUT was NOT called' 0 $script:materialCallCount
Check 'non-ok envelope: notification still fired (raw ping fell through)' 1 $script:notificationCallCount
Check 'non-ok envelope: notification body is the D-3 warning + the raw fallback' `
    "$(Get-MaterialMissingWarningLine -Reason 'composer_status=error')`nraw ping for T-nonok" $script:notificationLastMessage

# ---------- (f) operator work: no composer, no PUT, raw ping only ------------------------------
# T-next-operator-is-silent D4' (Bohr msg-5932 / msg-5934): a valid `NEXT: operator` is work,
# not a decision. The composer must not be asked for a question that does not exist, and the
# notification is the raw fallback the caller built (phrase + last_msg, no task text).
Write-Host ''
Write-Host "(f) Send-HumanParkAlert — operator_work_to_human never calls the composer (D4')"
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$script:DecisionComposerBackend = 'claude-code'
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-op' -Project 'p' -ThreadId 'T-op' `
    -Signature 'operator_work_to_human:msg-9' -LastMsgId 'msg-9' `
    -StopReason 'operator_work_to_human' -Rounds 0 -RawFallback 'raw ping for T-op'
Check 'operator work: composer was NOT called' 0 $script:composerCallCount
Check 'operator work: PUT was NOT called' 0 $script:materialCallCount
Check 'operator work: notification fired once' 1 $script:notificationCallCount
Check 'operator work: notification body is the raw fallback' 'raw ping for T-op' $script:notificationLastMessage
Check 'operator work (PR-3 switch off): no operator-material lookup' 0 $script:opLookupCalls
CheckTrue 'operator work: no pending decision was cached' ($pending.Count -eq 0)
# Same signature again: the notify dedupe still applies on this path.
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-op' -Project 'p' -ThreadId 'T-op' `
    -Signature 'operator_work_to_human:msg-9' -LastMsgId 'msg-9' `
    -StopReason 'operator_work_to_human' -Rounds 0 -RawFallback 'raw ping for T-op'
Check 'operator work: same signature does not re-notify' 1 $script:notificationCallCount

# ---------- extras.head_msg_id_read missing: PUT skipped (DM-4 / I-16) ------------------------
Write-Host ''
Write-Host 'Send-HumanParkAlert — missing extras.head_msg_id_read skips PUT (DM-4 / I-16)'
$noHeadEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    extras          = [PSCustomObject]@{ tail_fetch_error = 'chatroom outage' }
    output          = [PSCustomObject]@{
        question              = 'q?'
        options               = @()
        recommendation        = $null
        recommendation_reason = $null
        unknowns              = @()
    }
}
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $noHeadEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-nohead' -Project 'p' -ThreadId 'T-nohead' `
    -Signature 'human:msg-3' -LastMsgId 'msg-999' `
    -StopReason 'human' -Rounds 2 -RawFallback 'raw ping'
Check 'no head_msg_id_read: PUT was NOT called (fallback to last_msg_id is forbidden)' 0 $script:materialCallCount
Check 'no head_msg_id_read: notification still fired' 1 $script:notificationCallCount

# ---------- regression: hashtable envelope + hashtable output + hashtable options -------------
# PR #171 pre-merge review flagged this specific hole: an earlier version of Push-DecisionMaterial
# duck-typed the ENVELOPE but not the OUTPUT or the OPTION elements, so a hashtable-authored
# envelope (or a future refactor that switched the cache shape) would ship a PUT body carrying
# only { head_msg_id, signature, composer_status } and silently drop question / options /
# recommendation / gain / loss / unknowns.
#
# Pin: with an all-hashtable envelope, every material field appears in the PUT body byte-identical
# to the equivalent PSCustomObject envelope.
Write-Host ''
Write-Host 'Send-HumanParkAlert — hashtable envelope + hashtable output + hashtable options: all fields survive to the PUT body'
$hashOptions = @(
    @{ id = 'A'; label = 'first';  gain = 'gain-A'; loss = 'loss-A' },
    @{ id = 'B'; label = 'second'; gain = 'gain-B'; loss = 'loss-B' }
)
$hashOutput = @{
    question              = 'H: Adopt A or B?'
    options               = $hashOptions
    recommendation        = 'A'
    recommendation_reason = 'because reasons'
    unknowns              = @('unk-h1', 'unk-h2')
}
$hashEnvelope = @{
    composer_status = 'ok'
    signature       = 'human:msg-h1'
    extras          = @{ head_msg_id_read = 'msg-hhh'; tail_count = '3' }
    output          = $hashOutput
}

Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $hashEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-hash' -Project 'p' -ThreadId 'T-hash' `
    -Signature 'human:msg-h1' -LastMsgId 'msg-hhh' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'

Check 'hashtable envelope: PUT fired once (composer_status=ok read correctly)' 1 $script:materialCallCount
Check 'hashtable envelope: notification fired once' 1 $script:notificationCallCount

$sentBody = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'hashtable envelope: head_msg_id survives' 'msg-hhh' $sentBody.head_msg_id
Check 'hashtable envelope: question survives (was silently dropped before the fix)' `
    'H: Adopt A or B?' $sentBody.question
Check 'hashtable envelope: recommendation survives' 'A' $sentBody.recommendation
Check 'hashtable envelope: recommendation_reason survives' 'because reasons' $sentBody.recommendation_reason
CheckTrue 'hashtable envelope: unknowns is a 2-element array' `
    (@($sentBody.unknowns).Count -eq 2) `
    ("unknowns=" + ($sentBody.unknowns | ConvertTo-Json -Compress))
CheckTrue 'hashtable envelope: options is a 2-element array' `
    (@($sentBody.options).Count -eq 2) `
    ("options.Count=" + @($sentBody.options).Count)
Check 'hashtable envelope: options[0].id survives' 'A' @($sentBody.options)[0].id
Check 'hashtable envelope: options[0].label survives' 'first' @($sentBody.options)[0].label
Check 'hashtable envelope: options[0].gain survives (was defaulted to "" before the fix)' `
    'gain-A' @($sentBody.options)[0].gain
Check 'hashtable envelope: options[0].loss survives (was defaulted to "" before the fix)' `
    'loss-A' @($sentBody.options)[0].loss
Check 'hashtable envelope: options[1].gain survives' 'gain-B' @($sentBody.options)[1].gain
Check 'hashtable envelope: options[1].loss survives' 'loss-B' @($sentBody.options)[1].loss

# ---------- regression: PowerShell "0"-as-false trap on payload strings -----------------------
# PR #171 pre-merge review round 2 flagged that `if ($x)` is unsafe on user-visible payload
# strings — PowerShell evaluates the string literal "0" as $false. A composer output where
# question / recommendation / recommendation_reason equals "0" would be silently dropped from
# the PUT body under an implicit-cast guard. The `[string]::IsNullOrEmpty` guard treats "0" as
# a present-non-empty value, which is what "carry it to the receiver" actually means.
#
# The pin below sends "0" through every payload string field the wrapper gates on and asserts
# each one lands in the PUT body verbatim.
Write-Host ''
Write-Host 'Send-HumanParkAlert — payload strings equal to "0" survive to the PUT body (PS truthy-cast trap)'
$zeroStringEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-z'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-zzz' }
    output          = [PSCustomObject]@{
        question              = '0'
        options               = @(
            [PSCustomObject]@{ id = 'A'; label = '0'; gain = '0'; loss = '0' }
        )
        recommendation        = 'A'
        recommendation_reason = '0'
        unknowns              = @('0', 'unk')
    }
}
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $zeroStringEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-zero' -Project 'p' -ThreadId 'T-zero' `
    -Signature 'human:msg-z' -LastMsgId 'msg-zzz' `
    -StopReason 'human' -Rounds 1 -RawFallback 'raw ping'
Check 'zero-string envelope: PUT fired once' 1 $script:materialCallCount
$sentZero = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'question="0" survives (was silently dropped by if($question) before the fix)' `
    '0' $sentZero.question
Check 'recommendation_reason="0" survives' '0' $sentZero.recommendation_reason
# recommendation is currently constrained to A-Z by the Python validator, but the wrapper is
# downstream of the envelope shape; ship whatever the envelope claims.
Check 'recommendation="A" survives (control)' 'A' $sentZero.recommendation
# The option and unknowns "0" values were already null-guarded before the fix, so they were
# never affected by the truthy-cast trap. Pinning them here for regression-safety.
Check 'option label="0" survives' '0' @($sentZero.options)[0].label
Check 'option gain="0" survives' '0' @($sentZero.options)[0].gain
Check 'option loss="0" survives' '0' @($sentZero.options)[0].loss
CheckTrue 'unknowns=["0","unk"] survives with the "0" entry intact' `
    ((@($sentZero.unknowns).Count -eq 2) -and (@($sentZero.unknowns)[0] -eq '0')) `
    ("unknowns=" + ($sentZero.unknowns | ConvertTo-Json -Compress))

# Empty-string ≠ "0": pin that the guard still drops truly-empty strings (or absent fields),
# because sending `question: ""` to magickit would render a J-fresh page with an empty prompt.
Write-Host ''
Write-Host 'Send-HumanParkAlert — payload strings equal to "" are DROPPED (present-non-empty guard)'
$emptyStringEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-e'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-eee' }
    output          = [PSCustomObject]@{
        question              = ''
        options               = @()
        recommendation        = ''
        recommendation_reason = ''
        unknowns              = @()
    }
}
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $emptyStringEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-empty' -Project 'p' -ThreadId 'T-empty' `
    -Signature 'human:msg-e' -LastMsgId 'msg-eee' `
    -StopReason 'human' -Rounds 1 -RawFallback 'raw ping'
$sentEmpty = $script:materialLastCall.BodyJson | ConvertFrom-Json
CheckTrue 'empty-string question -> absent from PUT body' `
    (-not ($sentEmpty.PSObject.Properties.Name -contains 'question')) `
    ('question was carried: ' + ($sentEmpty | ConvertTo-Json -Compress))
CheckTrue 'empty-string recommendation -> absent from PUT body' `
    (-not ($sentEmpty.PSObject.Properties.Name -contains 'recommendation')) $sentEmpty
CheckTrue 'empty-string recommendation_reason -> absent from PUT body' `
    (-not ($sentEmpty.PSObject.Properties.Name -contains 'recommendation_reason')) $sentEmpty

# ---------- DM-6 second half: composer_status=ok + output=null skips the PUT --------------
# PR #171 pre-merge review round 3: the DM-6 headline says "composer_status != ok OR output
# 無しには PUT しない". The earlier version enforced only the composer_status half and would
# happily ship { head_msg_id, signature, composer_status: "ok" } when output was null —
# either landing as a valid-empty material on the receiver (worse than J-absent) or bouncing
# back a 400 that would repeat every parked-thread tick until the signature advanced. This
# envelope shape is pathological (Python's DecisionRequestEnvelope validator refuses to
# construct composer_status=ok + output=None), but the wrapper is downstream of that
# validator and must not assume it.
Write-Host ''
Write-Host 'Send-HumanParkAlert — composer_status=ok + output=null skips the PUT (DM-6 second half)'
$nullOutputEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    signature       = 'human:msg-n'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-nnn' }
    output          = $null
}
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $nullOutputEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'p/T-null-output' -Project 'p' -ThreadId 'T-null-output' `
    -Signature 'human:msg-n' -LastMsgId 'msg-nnn' `
    -StopReason 'human' -Rounds 1 -RawFallback 'raw ping for null-output'
Check 'null output: PUT was NOT called (DM-6 second half)' 0 $script:materialCallCount
Check 'null output: notification still fired (fail-open per D-34)' 1 $script:notificationCallCount
# Because Format-DecisionMessage returns $null on non-ok / missing output as well, the
# notification body should fall back to the raw ping. Same behaviour as the composer_status
# != ok case above.
Check 'null output: notification body is the D-3 warning + the raw fallback' `
    "$(Get-MaterialMissingWarningLine -Reason 'no_output')`nraw ping for null-output" $script:notificationLastMessage

# ---------- (e) I-17: PUT URL and link body share {project}/{thread_id} -----------------------
Write-Host ''
Write-Host '(e) Send-HumanParkAlert — PUT URL and notification body link share {project}/{thread_id}'
Reset-MaterialSpy
$pending = @{}
$notified = @{}
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified `
    -Key 'proj-x/T-share' -Project 'proj-x' -ThreadId 'T-share' `
    -Signature 'human:msg-5' -LastMsgId 'msg-777' `
    -StopReason 'human' -Rounds 3 -RawFallback 'raw ping'
$putUrl = $script:materialLastCall.Url
$notifBody = $script:notificationLastMessage
CheckTrue 'PUT URL contains {project}=proj-x' ($putUrl -match '/decisions/proj-x/') $putUrl
CheckTrue 'PUT URL contains {thread_id}=T-share' ($putUrl -match '/proj-x/T-share/') $putUrl
CheckTrue 'notification body contains the SAME {project}/{thread_id} in its link' `
    ($notifBody -match 'dashboard/decisions/proj-x/T-share') $notifBody


# ===============================================================================================
# T-composer-entrypoint-missing-drops-decision-cards (Bohr msg-6555 / msg-6557 / msg-6559 /
# msg-6561): D-1' launch shape, D-3 material-missing state, ⚠ line, digest section, bounded retry.
# ===============================================================================================
Write-Host ''
Write-Host "--- T-composer-entrypoint-missing-drops-decision-cards ---"

Write-Host ''
Write-Host "D-1' Get-ComposerCliArguments — python -m on the daemon's checked interpreter (r14), never the entry-point exe, never uv"
$cliArgs = Get-ComposerCliArguments -Backend 'claude-code' -Identity 'Composer' -TailCount 5
Check 'composer argv is -m spirrow_mindwire.decision_request.cli ...' `
    '-m|spirrow_mindwire.decision_request.cli|--backend|claude-code|--identity|Composer|--tail|5' ($cliArgs -join '|')
CheckTrue 'composer launch does not name the mindwire-compose-decision entry point' `
    (-not (($cliArgs -join ' ').Contains('mindwire-compose-decision'))) ($cliArgs -join ' ')
Check 'no --tail when TailCount=0' `
    '-m|spirrow_mindwire.decision_request.cli|--backend|stub|--identity|Composer' `
    ((Get-ComposerCliArguments -Backend 'stub' -Identity 'Composer' -TailCount 0) -join '|')
$composerFn = $functions | Where-Object { $_.Name -eq 'Invoke-ComposerCli' } | Select-Object -First 1
CheckTrue 'the composer is started through Invoke-DaemonPythonBounded (Start-DaemonPython), not uv' `
    ($composerFn.Extent.Text.Contains('Invoke-DaemonPythonBounded -Layout $daemonLayout') -and -not ($composerFn.Extent.Text -match "FileName\s*=\s*'uv'"))
# The loop launch lives in deploy/run-conductor.ps1, which runs the daemon when executed, so its
# argument list is pinned textually rather than by running it.
$runConductor = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor.ps1') -Raw -Encoding utf8
CheckTrue 'loop launch is python -m spirrow_mindwire.loop_runner through the daemon layout' `
    ($runConductor.Contains("-DaemonLayout `$daemonLayout") -and
     $runConductor.Contains("@('-m', 'spirrow_mindwire.loop_runner', '--mode', 'conductor')"))
CheckTrue 'loop launch no longer goes through the mindwire-loop entry point' `
    (-not ($runConductor -match "'run',\s*'mindwire-loop'"))

# The three skip branches, a composer failure, and a failed PUT each record material_missing and put
# the ⚠ line in that tick's notification.
Write-Host ''
Write-Host 'D-3 Send-HumanParkAlert — every missing outcome records state and warns in the notification'
$noHeadTailErr = [PSCustomObject]@{
    composer_status = 'ok'
    extras          = [PSCustomObject]@{ tail_fetch_error = "ModuleNotFoundError: No module named 'ulid'" }
    output          = [PSCustomObject]@{ question = 'q?'; options = @(); unknowns = @() }
}
$cases = @(
    @{ name = 'composer failed (no envelope)'; composer = @{ ok = $false; envelope = $null; error = 'boom' }; put = $null; reason = 'composer_failed' },
    @{ name = 'composer_status != ok'; composer = @{ ok = $true; envelope = $errorEnvelope; error = $null }; put = $null; reason = 'composer_status=error' },
    @{ name = 'no head_msg_id_read (tail_fetch_error carried)'; composer = @{ ok = $true; envelope = $noHeadTailErr; error = $null }; put = $null; reason = "no_head_msg_id_read: ModuleNotFoundError: No module named 'ulid'" },
    @{ name = 'output null'; composer = @{ ok = $true; envelope = $nullOutputEnvelope; error = $null }; put = $null; reason = 'no_output' },
    @{ name = 'PUT HTTP 500'; composer = @{ ok = $true; envelope = $freshEnvelope; error = $null }; put = @{ ok = $false; status = 500; body = 'x'; elapsed_ms = 1; error = 'HTTP 500' }; reason = 'put_http_500' },
    @{ name = 'PUT transport error'; composer = @{ ok = $true; envelope = $freshEnvelope; error = $null }; put = @{ ok = $false; status = $null; body = $null; elapsed_ms = 1; error = 'tls' }; reason = 'put_error' }
)
foreach ($c in $cases) {
    Reset-MaterialSpy
    $pending = @{}
    $notified = @{}
    $missing = @{}
    $script:composerReturn = $c.composer
    if ($c.put) { $script:materialReturn = $c.put }
    Send-HumanParkAlert -PendingDecisionsState $pending -NotifyState $notified -MaterialMissingState $missing `
        -Key 'p/T-mm' -Project 'p' -ThreadId 'T-mm' -Signature 'human:msg-10' -LastMsgId 'msg-10' `
        -StopReason 'human' -Rounds 2 -RawFallback 'raw ping'
    $script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }
    CheckTrue "$($c.name): recorded in material-missing" ($missing.ContainsKey('p/T-mm'))
    Check "$($c.name): reason" $c.reason $missing['p/T-mm'].reason
    Check "$($c.name): signature recorded" 'human:msg-10' $missing['p/T-mm'].signature
    Check "$($c.name): attempts = 1" 1 $missing['p/T-mm'].attempts
    Check "$($c.name): notification still fired" 1 $script:notificationCallCount
    Check "$($c.name): notification starts with the ⚠ line" `
        (Get-MaterialMissingWarningLine -Reason $c.reason) (($script:notificationLastMessage -split "`n")[0])
}

Write-Host ''
Write-Host 'D-3 Send-HumanParkAlert — a successful PUT clears the record and adds no ⚠ line'
Reset-MaterialSpy
$missing = @{ 'p/T-mm' = @{ signature = 'human:msg-9'; reason = 'composer_failed'; first_seen = '2026-10-04T00:00:00Z'; last_attempt = '2026-10-04T00:00:00Z'; attempts = 3 } }
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState @{} -MaterialMissingState $missing `
    -Key 'p/T-mm' -Project 'p' -ThreadId 'T-mm' -Signature 'human:msg-10' -LastMsgId 'msg-10' `
    -StopReason 'human' -Rounds 2 -RawFallback 'raw ping'
CheckTrue 'pushed: record removed' (-not $missing.ContainsKey('p/T-mm'))
CheckTrue 'pushed: notification carries no ⚠ line' (-not $script:notificationLastMessage.StartsWith('⚠'))

Write-Host ''
Write-Host 'D-3 ⚠ line keeps the notification inside the Discord budget'
Reset-MaterialSpy
$script:materialReturn = @{ ok = $false; status = 503; body = 'x'; elapsed_ms = 1; error = 'HTTP 503' }
$bigEnvelope = [PSCustomObject]@{
    composer_status = 'ok'
    extras          = [PSCustomObject]@{ head_msg_id_read = 'msg-1' }
    output          = [PSCustomObject]@{
        question = ('Q' * 600); options = @(
            [PSCustomObject]@{ id = 'A'; label = ('a' * 300); gain = ('g' * 300); loss = ('l' * 300) },
            [PSCustomObject]@{ id = 'B'; label = ('b' * 300); gain = ('g' * 300); loss = ('l' * 300) })
        recommendation = 'A'; recommendation_reason = ('r' * 400); unknowns = @(('u' * 300))
    }
}
$script:composerReturn = @{ ok = $true; envelope = $bigEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState @{} -MaterialMissingState @{} `
    -Key 'p/T-big' -Project 'p' -ThreadId 'T-big' -Signature 'human:msg-1' -LastMsgId 'msg-1' `
    -StopReason 'human' -Rounds 1 -RawFallback 'raw ping'
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }
CheckTrue 'warned notification is within $DecisionMessageDiscordBudget' `
    ($script:notificationLastMessage.Length -le $script:DecisionMessageDiscordBudget) "len=$($script:notificationLastMessage.Length)"
CheckTrue 'warned notification starts with the ⚠ line' ($script:notificationLastMessage.StartsWith('⚠'))

Write-Host ''
Write-Host 'D-3 Set-MaterialMissing / Clear-MaterialMissingIfAdvanced'
$mm = @{}
$t0 = [datetime]::Parse('2026-10-04T00:00:00Z').ToUniversalTime()
Set-MaterialMissing -State $mm -Key 'k' -Signature 's1' -Reason 'r1' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'human' -Rounds 1 -Now $t0
Set-MaterialMissing -State $mm -Key 'k' -Signature 's1' -Reason 'r2' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'human' -Rounds 1 -Now $t0.AddHours(1)
Check 'same signature: attempts bumped' 2 $mm['k'].attempts
Check 'same signature: first_seen kept' $t0.ToString('o') $mm['k'].first_seen
Check 'same signature: latest reason kept' 'r2' $mm['k'].reason
Set-MaterialMissing -State $mm -Key 'k' -Signature 's2' -Reason 'r3' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'human' -Rounds 1 -Now $t0.AddHours(2)
Check 'new signature: attempts restart' 1 $mm['k'].attempts
Clear-MaterialMissingIfAdvanced -State $mm -Key 'k' -Signature 's2'
CheckTrue 'same signature verdict: record kept' ($mm.ContainsKey('k'))
Clear-MaterialMissingIfAdvanced -State $mm -Key 'k' -Signature 's3'
CheckTrue 'advanced signature: record removed' (-not $mm.ContainsKey('k'))
# A state file re-read through ConvertFrom-Json hands timestamps back as [DateTime].
$mmRoundTrip = @{ k = (@{ signature = 's1'; first_seen = '2026-10-04T00:00:00Z'; attempts = 1 } | ConvertTo-Json | ConvertFrom-Json) }
Set-MaterialMissing -State $mmRoundTrip -Key 'k' -Signature 's1' -Reason 'r' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'human' -Rounds 1 -Now $t0.AddHours(5)
Check 'round-tripped first_seen stays the same UTC instant' $t0.ToString('o') $mmRoundTrip['k'].first_seen

Write-Host ''
Write-Host 'D-3 Invoke-MaterialMissingRetry — at most once per interval, no notification, cleared on success'
function New-MissingRecord {
    param([string]$Reason, [datetime]$LastAttempt)
    return @{ signature = 'human:msg-20'; reason = $Reason; first_seen = $LastAttempt.ToString('o'); last_attempt = $LastAttempt.ToString('o');
        attempts = 1; project = 'p'; thread_id = 'T-r'; last_msg_id = 'msg-20'; stop_reason = 'human'; rounds = 2 }
}
$now = [datetime]::Parse('2026-10-04T10:00:00Z').ToUniversalTime()
Reset-MaterialSpy
$script:composerCallCount = 0
$mm = @{ 'p/T-r' = (New-MissingRecord -Reason 'composer_failed' -LastAttempt $now.AddMinutes(-30)) }
$n = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState @{} -LiveKeys @('p/T-r') -Now $now -Interval ([TimeSpan]::FromHours(1))
Check 'under an hour since the last attempt: not retried' 0 $n
Check 'under an hour: composer not called' 0 $script:composerCallCount
Check 'under an hour: no PUT' 0 $script:materialCallCount

# Stale cached envelope (the broken one) must be dropped so the composer runs again.
$pending = @{ 'p/T-r' = @{ signature = 'human:msg-20'; envelope = $noHeadTailErr; cached_at = 'x' } }
$mm = @{ 'p/T-r' = (New-MissingRecord -Reason 'no_head_msg_id_read' -LastAttempt $now.AddMinutes(-61)) }
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$n = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState $pending -LiveKeys @('p/T-r') -Now $now -Interval ([TimeSpan]::FromHours(1))
Check 'over an hour: retried once' 1 $n
Check 'over an hour: composer re-run (broken cached envelope dropped)' 1 $script:composerCallCount
Check 'over an hour: PUT fired once' 1 $script:materialCallCount
Check 'retry PUT carries the composer-read head (I-16), not last_msg_id' 'msg-777' (($script:materialLastCall.BodyJson | ConvertFrom-Json).head_msg_id)
Check 'retry: NO notification' 0 $script:notificationCallCount
CheckTrue 'retry success: record cleared' (-not $mm.ContainsKey('p/T-r'))

Reset-MaterialSpy
$script:composerCallCount = 0
$mm = @{ 'p/T-r' = (New-MissingRecord -Reason 'composer_failed' -LastAttempt $now.AddHours(-2)) }
$script:composerReturn = @{ ok = $false; envelope = $null; error = 'still broken' }
$null = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState @{} -LiveKeys @('p/T-r') -Now $now -Interval ([TimeSpan]::FromHours(1))
CheckTrue 'retry failure: record kept' ($mm.ContainsKey('p/T-r'))
Check 'retry failure: attempts bumped' 2 $mm['p/T-r'].attempts
Check 'retry failure: last_attempt moved to now (next retry in an hour)' $now.ToString('o') $mm['p/T-r'].last_attempt
Check 'retry failure: no notification' 0 $script:notificationCallCount
$script:composerCallCount = 0
$null = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState @{} -LiveKeys @('p/T-r') -Now $now.AddMinutes(10) -Interval ([TimeSpan]::FromHours(1))
Check 'just retried: the next tick does not retry again' 0 $script:composerCallCount

# A PUT failure reuses the cached (good) envelope instead of paying for another composer run.
Reset-MaterialSpy
$script:composerCallCount = 0
$pending = @{ 'p/T-r' = @{ signature = 'human:msg-20'; envelope = $freshEnvelope; cached_at = 'x' } }
$mm = @{ 'p/T-r' = (New-MissingRecord -Reason 'put_http_502' -LastAttempt $now.AddHours(-2)) }
$null = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState $pending -LiveKeys @('p/T-r') -Now $now -Interval ([TimeSpan]::FromHours(1))
Check 'put_* reason: cached envelope reused (no composer call)' 0 $script:composerCallCount
Check 'put_* reason: PUT retried' 1 $script:materialCallCount
CheckTrue 'put_* reason: cleared on success' (-not $mm.ContainsKey('p/T-r'))

$mm = @{ 'p/T-gone' = (New-MissingRecord -Reason 'composer_failed' -LastAttempt $now.AddHours(-2)) }
Reset-MaterialSpy
$null = Invoke-MaterialMissingRetry -MissingState $mm -PendingDecisionsState @{} -LiveKeys @('p/T-other') -Now $now -Interval ([TimeSpan]::FromHours(1))
CheckTrue 'key no longer in the sweep list: dropped, not retried' (-not $mm.ContainsKey('p/T-gone'))
Check 'key no longer in the sweep list: no PUT' 0 $script:materialCallCount

Write-Host ''
Write-Host 'D-3 digest — 材料未送信の判断待ち section'
$mm = @{
    'p/T-new' = @{ signature = 's'; reason = 'put_http_500'; first_seen = $now.AddHours(-1).ToString('o'); attempts = 1 }
    'p/T-old' = @{ signature = 's'; reason = 'no_head_msg_id_read'; first_seen = $now.AddHours(-8).ToString('o'); attempts = 8 }
}
$mmLines = Get-MaterialMissingDigestLines -State $mm -Now $now
CheckTrue 'header carries the count' ($mmLines[0].Contains(': 2 件')) $mmLines[0]
CheckTrue 'oldest first' ($mmLines[1].Contains('p/T-old') -and $mmLines[2].Contains('p/T-new')) ($mmLines -join ' | ')
CheckTrue 'row carries reason and elapsed time' ($mmLines[1].Contains('reason=no_head_msg_id_read') -and $mmLines[1].Contains('経過=8h')) $mmLines[1]
Check 'empty state -> no lines' 0 (Get-MaterialMissingDigestLines -State @{} -Now $now).Count
$digestMm = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -MaterialMissingLines $mmLines
CheckTrue 'digest renders the section' ($digestMm.Contains('材料未送信の判断待ち') -and $digestMm.Contains('p/T-old')) $digestMm
$digestNone = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} -Now $now
CheckTrue 'no records -> digest has no such section' (-not $digestNone.Contains('材料未送信'))
# Budget: many rows must not push the digest past the budget.
$many = @{}
for ($i = 0; $i -lt 60; $i++) {
    $many["proj/T-$i-" + ('x' * 40)] = @{ signature = 's'; reason = ('no_head_msg_id_read: ' + ('e' * 80)); first_seen = $now.AddHours(-$i).ToString('o'); attempts = $i }
}
$digestMany = New-DailyDigest -QuarantineState @{} -EvaluatedState @{} -HeadsByProject @{} -ControlByProject @{} `
    -Now $now -Budget 1900 -MaterialMissingLines (Get-MaterialMissingDigestLines -State $many -Now $now)
CheckTrue 'many records: digest stays within budget' ($digestMany.Length -le 1900) "len=$($digestMany.Length)"
CheckTrue 'many records: header keeps the true count' ($digestMany.Contains(': 60 件'))
CheckTrue 'many records: overflow marker present' ($digestMany -match '\+\d+ 件（省略）')

# ===============================================================================================
# T-decider-conductor-hook 2e-2b-2 (Bohr msg-8616, against magickit#109 per operator msg-8577):
# the material PUT carries Jev's `jev` for exactly the head the composer read, unchanged, and
# leaves the key out when there is none. One push, fail-open; the log line says jev=present|absent.
# ===============================================================================================
Write-Host ''
Write-Host '--- 2e-2b-2: jev on the material PUT ---'
$script:logLines = New-Object System.Collections.Generic.List[string]
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
function Invoke-JevPush {
    param($Jev, [string]$Err = $null)
    Reset-MaterialSpy
    $script:jevCalls.Clear()
    $script:logLines.Clear()
    $script:jevReturn = @{ jev = $Jev; error = $(if ($Err) { $Err } else { $null }) }
    return Push-DecisionMaterial -NotifyState @{} -Key 'p/T-jev' -Signature 'human:msg-1' `
        -Project 'p' -ThreadId 'T-jev' -StopReason 'human' -Envelope $freshEnvelope
}
function Get-Logged { return ($script:logLines -join "`n") }
$jevObj = [PSCustomObject]@{ should_ask_human = 0.12; rule = 'R3'; model_version = 'jev/tierc-v4' }

$r = Invoke-JevPush -Jev $jevObj
Check 'jev present: the PUT is sent once' 1 $script:materialCallCount
Check 'jev present: looked up once' 1 $script:jevCalls.Count
Check 'jev present: looked up for the composer-read head' 'msg-777' $script:jevCalls[0].HeadMsgId
Check 'jev present: looked up for this project' 'p' $script:jevCalls[0].Project
Check 'jev present: looked up for this thread' 'T-jev' $script:jevCalls[0].ThreadId
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
CheckTrue 'jev present: the body carries jev' ($b.PSObject.Properties.Name -contains 'jev') $script:materialLastCall.BodyJson
Check 'jev present: should_ask_human unchanged' 0.12 $b.jev.should_ask_human
Check 'jev present: rule unchanged' 'R3' $b.jev.rule
Check 'jev present: model_version unchanged' 'jev/tierc-v4' $b.jev.model_version
Check 'jev present: outcome pushed' 'pushed' $r.outcome
CheckTrue 'jev present: log line says jev=present' ((Get-Logged) -match 'material push: p/T-jev .*jev=present') (Get-Logged)

# Not validated or stripped by the wrapper (msg-6648): an object magickit will refuse goes out as is.
$bad = [PSCustomObject]@{ should_ask_human = 0.5; rule = 'R1'; extra = 'x' }
$null = Invoke-JevPush -Jev $bad
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
CheckTrue 'jev as given: a key magickit drops is not stripped here' ($b.jev.PSObject.Properties.Name -contains 'extra') $script:materialLastCall.BodyJson
CheckTrue 'jev as given: a missing model_version is not filled in here' (-not ($b.jev.PSObject.Properties.Name -contains 'model_version')) $script:materialLastCall.BodyJson

# No annotation -> the key is absent (not null), so magickit clears an older head's jev.
$r = Invoke-JevPush -Jev $null
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'jev absent: the PUT is still sent' 1 $script:materialCallCount
CheckTrue 'jev absent: no jev key in the body' (-not ($b.PSObject.Properties.Name -contains 'jev')) $script:materialLastCall.BodyJson
CheckTrue 'jev absent: log line says jev=absent' ((Get-Logged) -match 'material push: p/T-jev stop_reason=human detail=- head=msg-777 replaced=False jev=absent rules_hash=absent rules=absent spawn_blocked=absent \(42 ms\)') (Get-Logged)
Check 'jev absent: outcome pushed' 'pushed' $r.outcome

Write-Host 'PR-A2 item 5 — stop_reason= / detail= on the material push line and in material-missing'
# Two details under the same stop_reason: each line carries the value it was given, not a fixed one.
foreach ($d in @('pr_gate_unrouted', 'pr_gate_escalated')) {
    Reset-MaterialSpy
    $script:logLines.Clear()
    $script:jevReturn = @{ jev = $null; error = $null }
    $null = Push-DecisionMaterial -NotifyState @{} -Key 'p/T-sd' -Signature "human:$d" `
        -Project 'p' -ThreadId 'T-sd' -StopReason 'human' -Envelope $freshEnvelope -Detail $d
    CheckTrue "push line carries stop_reason=human detail=$d" ((Get-Logged) -match "^material push: p/T-sd stop_reason=human detail=$d head=msg-777 ") (Get-Logged)
}
$mmD = @{}
Set-MaterialMissing -State $mmD -Key 'k' -Signature 's1' -Reason 'r' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'human' -Rounds 1 -Detail 'pr_gate_escalated'
Check 'material-missing records the detail it was given' 'pr_gate_escalated' $mmD['k'].detail
Check 'material-missing records the stop_reason with it' 'human' $mmD['k'].stop_reason
Set-MaterialMissing -State $mmD -Key 'k2' -Signature 's1' -Reason 'r' -Project 'p' -ThreadId 'T' -LastMsgId 'm' -StopReason 'round_cap' -Rounds 1
CheckTrue 'material-missing without a detail records null' ($null -eq $mmD['k2'].detail)
# The retry carries the recorded detail into its push line and keeps it on a failed retry.
$retryNow = [datetime]::Parse('2026-10-04T10:00:00Z').ToUniversalTime()
$recD = @{ signature = 'human:msg-20'; reason = 'composer_failed'; first_seen = $retryNow.AddHours(-2).ToString('o'); last_attempt = $retryNow.AddHours(-2).ToString('o');
    attempts = 1; project = 'p'; thread_id = 'T-rd'; last_msg_id = 'msg-20'; stop_reason = 'human'; detail = 'pr_gate_unrouted'; rounds = 2 }
$mmR = @{ 'p/T-rd' = $recD }
Reset-MaterialSpy
$script:logLines.Clear()
$script:composerReturn = @{ ok = $false; envelope = $null; error = 'still broken' }
$null = Invoke-MaterialMissingRetry -MissingState $mmR -PendingDecisionsState @{} -LiveKeys @('p/T-rd') -Now $retryNow -Interval ([TimeSpan]::FromHours(1))
CheckTrue 'retry: skip line carries the recorded stop_reason/detail' ((Get-Logged) -match 'material push skipped: p/T-rd stop_reason=human detail=pr_gate_unrouted ') (Get-Logged)
Check 'retry failure: the record keeps its detail' 'pr_gate_unrouted' $mmR['p/T-rd'].detail

# PR #737 gate round 1, Obj-2: the primary alert path carries the stop line's detail through
# Send-HumanParkAlert into the push line and the material-missing record, and the sweep binds the
# verdict's detail to that parameter.
Reset-MaterialSpy
$script:logLines.Clear()
$script:jevReturn = @{ jev = $null; error = $null }
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState @{} -MaterialMissingState @{} `
    -Key 'p/T-ha' -Project 'p' -ThreadId 'T-ha' -Signature 'human:msg-30' -LastMsgId 'msg-30' `
    -StopReason 'human' -Rounds 2 -RawFallback 'raw ping' -StopDetail 'pr_gate_escalated'
CheckTrue 'alert: push line carries the verdict detail' ((Get-Logged) -match '(?m)^material push: p/T-ha stop_reason=human detail=pr_gate_escalated head=msg-777 ') (Get-Logged)
Reset-MaterialSpy
$script:logLines.Clear()
$mmA = @{}
$script:composerReturn = @{ ok = $false; envelope = $null; error = 'composer down' }
Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState @{} -MaterialMissingState $mmA `
    -Key 'p/T-hm' -Project 'p' -ThreadId 'T-hm' -Signature 'human:msg-31' -LastMsgId 'msg-31' `
    -StopReason 'human' -Rounds 2 -RawFallback 'raw ping' -StopDetail 'pr_gate_unrouted'
CheckTrue 'alert, missing material: skip line carries the verdict detail' ((Get-Logged) -match 'material push skipped: p/T-hm stop_reason=human detail=pr_gate_unrouted ') (Get-Logged)
Check 'alert, missing material: the record keeps the verdict detail' 'pr_gate_unrouted' $mmA['p/T-hm'].detail
$script:composerReturn = @{ ok = $true; envelope = $freshEnvelope; error = $null }
$alertCalls = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Send-HumanParkAlert' }, $true)
CheckTrue 'sweep binds -StopDetail $verdict.detail on its Send-HumanParkAlert call' `
    (@($alertCalls | Where-Object { $_.Extent.Text -match '-StopDetail\s+\$verdict\.detail\b' }).Count -ge 1) `
    ((@($alertCalls | ForEach-Object { $_.Extent.Text }) -join ' || '))

# A failed lookup is fail-open: PUT without jev, the reason on the push line, one PUT (no retry).
$r = Invoke-JevPush -Jev $null -Err 'timed out'
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'lookup failed: the PUT is still sent once' 1 $script:materialCallCount
CheckTrue 'lookup failed: no jev key in the body' (-not ($b.PSObject.Properties.Name -contains 'jev')) $script:materialLastCall.BodyJson
CheckTrue 'lookup failed: the reason is on the push line' ((Get-Logged) -match 'jev=absent \(lookup failed: timed out\)') (Get-Logged)

# A rejected PUT with jev is one attempt, and the failure line says jev was sent.
$script:materialReturn = @{ ok = $false; status = 400; body = '{"detail":"invalid jev"}'; elapsed_ms = 3; error = 'HTTP 400' }
$r = Invoke-JevPush -Jev $jevObj
Check 'PUT 400 with jev: one PUT, no retry without jev' 1 $script:materialCallCount
Check 'PUT 400 with jev: outcome missing (existing fail-open path)' 'missing' $r.outcome
CheckTrue 'PUT 400 with jev: failure line says jev=present' ((Get-Logged) -match 'material push FAILED \(non-fatal\): p/T-jev stop_reason=human detail=- head=msg-777 jev=present rules_hash=absent rules=absent spawn_blocked=absent — HTTP 400') (Get-Logged)
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }

# A throwing seam is a wiring bug, but must not sink the push.
function Get-JevMaterial { param([string]$Project, [string]$ThreadId, [string]$HeadMsgId) throw 'boom' }
Reset-MaterialSpy
$script:logLines.Clear()
$r = Push-DecisionMaterial -NotifyState @{} -Key 'p/T-jev' -Signature 'human:msg-1' `
    -Project 'p' -ThreadId 'T-jev' -StopReason 'human' -Envelope $freshEnvelope
Check 'throwing lookup: the PUT is still sent' 1 $script:materialCallCount
Check 'throwing lookup: outcome pushed' 'pushed' $r.outcome
CheckTrue 'throwing lookup: the reason is on the push line' ((Get-Logged) -match 'jev=absent \(lookup failed: unhandled') (Get-Logged)

# Skip branches never look up (no PUT, nothing to attach).
function Get-JevMaterial {
    param([string]$Project, [string]$ThreadId, [string]$HeadMsgId)
    $script:jevCalls.Add(@{ HeadMsgId = $HeadMsgId }); return @{ jev = $null; error = $null }
}
$script:jevCalls.Clear()
$null = Push-DecisionMaterial -NotifyState @{} -Key 'p/T-jev' -Signature 'human:msg-1' `
    -Project 'p' -ThreadId 'T-jev' -StopReason 'human' -Envelope ([PSCustomObject]@{ composer_status = 'failed' })
Check 'skipped push: no lookup' 0 $script:jevCalls.Count

# The real Get-JevMaterial: argv and output handling, with Invoke-BoundedUvProbe stubbed.
Write-Host ''
Write-Host 'Get-JevMaterial (real) — argv and output parsing'
$script:probeArgs = $null
$script:probeReturn = $null
function Invoke-BoundedUvProbe {
    param([string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label)
    $script:probeArgs = $Arguments
    return $script:probeReturn
}
$JevMaterialProbeTimeoutSeconds = 5
$tiercAnnotationsPath = 'C:\data\state\tierc_annotations.jsonl'
function Get-ArgAfter { param([string]$Flag) return $script:probeArgs[([array]::IndexOf($script:probeArgs, $Flag) + 1)] }
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"jev": {"should_ask_human": 0.12, "rule": "R3", "model_version": "jev/tierc-v4"}}'; stderr = ''; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
CheckTrue 'real: argv runs scripts\jev_material.py' ("$($script:probeArgs[0])".EndsWith('jev_material.py')) ($script:probeArgs -join ' ')
Check 'real: argv carries the annotations path' 'C:\data\state\tierc_annotations.jsonl' (Get-ArgAfter '--annotations')
Check 'real: argv carries the project' 'p' (Get-ArgAfter '--project')
Check 'real: argv carries the thread' 'T-a' (Get-ArgAfter '--thread-id')
Check 'real: argv carries the head' 'msg-9' (Get-ArgAfter '--head-msg-id')
Check 'real: jev rule parsed' 'R3' $g.jev.rule
Check 'real: jev model_version parsed' 'jev/tierc-v4' $g.jev.model_version
CheckTrue 'real: no error on success' ($null -eq $g.error)
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"jev": null}'; stderr = ''; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
CheckTrue 'real: jev null -> $null, no error' (($null -eq $g.jev) -and ($null -eq $g.error))
$script:probeReturn = @{ ok = $false; timedOut = $true; code = $null; stdout = ''; stderr = ''; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
Check 'real: timeout -> error, no jev' 'timed out' $g.error
$script:probeReturn = @{ ok = $false; timedOut = $false; code = 1; stdout = ''; stderr = 'jev_material: annotations unreadable: denied'; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
CheckTrue 'real: exit 1 -> error carries the exit and stderr' ("$($g.error)" -match '^exit 1 — jev_material: annotations unreadable') "$($g.error)"
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = 'not json'; stderr = ''; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
Check 'real: unparseable stdout -> error' 'output unparseable' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"other": 1}'; stderr = ''; error = $null }
$g = & $script:realGetJevMaterial -Project 'p' -ThreadId 'T-a' -HeadMsgId 'msg-9'
Check 'real: no jev key -> error' 'output has no jev key' $g.error
function Write-Log { param([string]$Message) }

# ===============================================================================================
# T-material-put-sends-rules-hash (Bohr msg-9992 §3 / msg-9994): extras.rules_hash -> the PUT body's
# `rules_hash` when non-empty, the key left out otherwise; the push log line always says
# rules_hash=<sha>|absent (the "value B sent" source for Done-when 1).
# ===============================================================================================
Write-Host ''
Write-Host '--- rules_hash on the material PUT ---'
$script:logLines = New-Object System.Collections.Generic.List[string]
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
$script:jevReturn = @{ jev = $null; error = $null }
$rulesSha = 'a' * 64
function Invoke-RulesHashPush {
    param($Envelope)
    Reset-MaterialSpy
    $script:logLines.Clear()
    Push-DecisionMaterial -NotifyState @{} -Key 'p/T-rh' -Signature 'human:msg-1' `
        -Project 'p' -ThreadId 'T-rh' -StopReason 'human' -Envelope $Envelope | Out-Null
    return $script:materialLastCall.BodyJson
}
foreach ($shape in @('hashtable', 'pscustomobject')) {
    $json = Invoke-RulesHashPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_snapshot = 'saved' })
    Check "${shape}: rules_hash present -> carried on the body" $rulesSha ($json | ConvertFrom-Json).rules_hash
    $logged = $script:logLines -join "`n"
    CheckTrue "${shape}: pushed log line carries rules_hash=<sha>" `
        ($logged -match "material push: p/T-rh stop_reason=human detail=- head=msg-777 .*rules_hash=$rulesSha rules_snapshot=saved") $logged

    $commitSha = 'c' * 40
    $json = Invoke-RulesHashPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_snapshot = 'saved'; rules_commit = $commitSha; rules_origin = 'judged' })
    $logged = $script:logLines -join "`n"
    CheckTrue "${shape}: log line carries rules_commit and rules_origin after the snapshot" `
        ($logged -match "rules_hash=$rulesSha rules_snapshot=saved rules_commit=$commitSha rules_origin=judged ") $logged
    CheckTrue "${shape}: rules_commit is not put on the PUT body" (-not ($json -match '"rules_commit"')) $json

    $json = Invoke-RulesHashPush (New-ParkedEnvelope $shape @{})
    CheckTrue "${shape}: rules_hash absent -> key absent from the body" `
        (-not (($json | ConvertFrom-Json).PSObject.Properties.Name -contains 'rules_hash')) $json
    CheckTrue "${shape}: rules_hash absent -> never sent as null" (-not ($json -match '"rules_hash"')) $json
    $logged = $script:logLines -join "`n"
    CheckTrue "${shape}: pushed log line says rules_hash=absent" ($logged -match 'material push: .*rules_hash=absent') $logged

    $json = Invoke-RulesHashPush (New-ParkedEnvelope $shape @{ rules_hash = '' })
    CheckTrue "${shape}: empty rules_hash -> key absent from the body" (-not ($json -match '"rules_hash"')) $json

    $json = Invoke-RulesHashPush (New-ParkedEnvelope $shape @{ rules_hash_error = 'TierCRulesError: not readable' })
    CheckTrue "${shape}: hash failed -> key absent from the body" (-not ($json -match '"rules_hash"')) $json
    $logged = $script:logLines -join "`n"
    CheckTrue "${shape}: hash failed -> log line carries rules_hash_error" `
        ($logged -match 'rules_hash=absent \(rules_hash_error: TierCRulesError: not readable\)') $logged
}
# A failed PUT logs the hash it tried to send, too.
$script:materialReturn = @{ ok = $false; status = 500; body = 'boom'; elapsed_ms = 1; error = $null }
$json = Invoke-RulesHashPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_snapshot = 'failed' })
$logged = $script:logLines -join "`n"
CheckTrue 'PUT failed: FAILED log line carries rules_hash=<sha>' `
    ($logged -match "material push FAILED .*rules_hash=$rulesSha rules_snapshot=failed rules=absent spawn_blocked=absent — HTTP 500") $logged
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }
function Write-Log { param([string]$Message) }

# ===============================================================================================
# T-material-put-sends-rules-list (Bohr msg-11053 §3-§5 / msg-11055 §3'-§5'): extras.rules_json ->
# the body's `rules` array (type-checked before rebuilding), the log token rules=sent|absent|
# dropped, and the one-shot retry without `rules` on 409 RuleCatalogConflict / 400
# InvalidMaterialPayload.
# ===============================================================================================
Write-Host ''
Write-Host '--- rules list on the material PUT ---'
$script:logLines = New-Object System.Collections.Generic.List[string]
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
# A spy that records every PUT and answers from a queue (the last answer repeats).
$script:putBodies = New-Object System.Collections.Generic.List[string]
$script:putAnswers = @()
function Invoke-MaterialPut {
    param([string]$Url, [string]$BodyJson, [int]$TimeoutSec = 10)
    $script:putBodies.Add($BodyJson)
    $script:materialLastCall = @{ Url = $Url; BodyJson = $BodyJson; TimeoutSec = $TimeoutSec }
    $i = [Math]::Min($script:putBodies.Count - 1, $script:putAnswers.Count - 1)
    return $script:putAnswers[$i]
}
$okAnswer = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 7; error = $null }
function Invoke-RulesListPush {
    param($Envelope, [object[]]$Answers = @($okAnswer))
    $script:putBodies.Clear()
    $script:logLines.Clear()
    $script:putAnswers = $Answers
    return Push-DecisionMaterial -NotifyState @{} -Key 'p/T-rl' -Signature 'human:msg-1' `
        -Project 'p' -ThreadId 'T-rl' -StopReason 'human' -Envelope $Envelope
}
$oneRule = '[{"id":"rule_1","text":"金銭的コストの増加"}]'
$sixRules = '[' + ((1..6 | ForEach-Object { '{"id":"rule_' + $_ + '","text":"条文 ' + $_ + '"}' }) -join ',') + ']'

foreach ($shape in @('hashtable', 'pscustomobject')) {
    # One rule: still a JSON array on the wire (ConvertFrom-Json / ConvertTo-Json unrolling).
    $r = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_json = $oneRule })
    $json = $script:putBodies[0]
    CheckTrue "${shape}: one rule is sent as an array" ($json -match '"rules":\[\{"id":"rule_1","text":"金銭的コストの増加"\}\]') $json
    Check "${shape}: rules_hash still sent with rules" $rulesSha ($json | ConvertFrom-Json).rules_hash
    $logged = $script:logLines -join "`n"
    CheckTrue "${shape}: log says rules=sent(n=1)" ($logged -match "material push: p/T-rl .*rules_hash=$rulesSha rules=sent\(n=1\) spawn_blocked=absent \(7 ms\)") $logged
    Check "${shape}: one PUT on success" 1 $script:putBodies.Count

    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_json = $sixRules })
    $b = $script:putBodies[0] | ConvertFrom-Json
    Check "${shape}: six rules sent" 6 @($b.rules).Count
    Check "${shape}: declared order kept" 'rule_6' @($b.rules)[5].id
    CheckTrue "${shape}: log says rules=sent(n=6)" (($script:logLines -join "`n") -match 'rules=sent\(n=6\)') ($script:logLines -join "`n")

    # Extra keys are dropped on rebuild.
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_json = '[{"id":"rule_1","text":"t","note":"n","x":1}]' })
    $item = @(($script:putBodies[0] | ConvertFrom-Json).rules)[0]
    Check "${shape}: extra keys dropped" 'id,text' (($item.PSObject.Properties.Name) -join ',')

    # No hash -> never a rules key (receiver 400s `rules` without `rules_hash`).
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_json = $oneRule })
    CheckTrue "${shape}: rules_json without a hash -> no rules key" (-not ($script:putBodies[0] -match '"rules"')) $script:putBodies[0]
    CheckTrue "${shape}: rules_json without a hash -> log says dropped" (($script:logLines -join "`n") -match 'rules=dropped \(wrapper: no rules_hash\)') ($script:logLines -join "`n")

    # Python withheld the list -> its reason on the log, hash still sent.
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha; rules_list_error = 'rules has 51 items (want 1..50)' })
    CheckTrue "${shape}: rules_list_error -> no rules key" (-not ($script:putBodies[0] -match '"rules"')) $script:putBodies[0]
    Check "${shape}: rules_list_error -> hash kept" $rulesSha ($script:putBodies[0] | ConvertFrom-Json).rules_hash
    CheckTrue "${shape}: rules_list_error -> log says dropped with the reason" (($script:logLines -join "`n") -match 'rules=dropped \(rules has 51 items \(want 1\.\.50\)\)') ($script:logLines -join "`n")

    # Nothing about the list -> rules=absent.
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ rules_hash = $rulesSha })
    CheckTrue "${shape}: no rules_json -> log says rules=absent" (($script:logLines -join "`n") -match "rules_hash=$rulesSha rules=absent") ($script:logLines -join "`n")
}

# ConvertFrom-RulesJson: each stage refuses, the hash is kept, the log names the stage.
foreach ($case in @(
        @{ name = 'top level object'; json = '{"id":"rule_1","text":"t"}'; why = 'top level is not an array' },
        @{ name = 'unparseable'; json = '[{"id":'; why = 'unparseable' },
        @{ name = 'empty array'; json = '[]'; why = '0 items' },
        @{ name = '51 items'; json = ('[' + ((1..51 | ForEach-Object { '{"id":"rule_' + $_ + '","text":"t"}' }) -join ',') + ']'); why = '51 items' },
        @{ name = 'item is a string'; json = '["rule_1"]'; why = 'item 0 is not an object' },
        @{ name = 'id is a number'; json = '[{"id":1,"text":"t"}]'; why = 'item 0 id is not a non-blank string' },
        @{ name = 'text is null'; json = '[{"id":"rule_1","text":null}]'; why = 'item 0 text is not a non-blank string' },
        @{ name = 'text is blank'; json = '[{"id":"rule_1","text":"  "}]'; why = 'item 0 text is not a non-blank string' }
    )) {
    $c = ConvertFrom-RulesJson -Json $case.json
    CheckTrue "ConvertFrom-RulesJson $($case.name): refused" ($null -eq $c.rules) "$($c.error)"
    CheckTrue "ConvertFrom-RulesJson $($case.name): stage named" ("$($c.error)".StartsWith($case.why)) "$($c.error)"
    $null = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_json = $case.json })
    CheckTrue "push with $($case.name): no rules key" (-not ($script:putBodies[0] -match '"rules"')) $script:putBodies[0]
    Check "push with $($case.name): hash kept" $rulesSha ($script:putBodies[0] | ConvertFrom-Json).rules_hash
    CheckTrue "push with $($case.name): log says rules=dropped (wrapper: ...)" (($script:logLines -join "`n") -match 'rules=dropped \(wrapper: ') ($script:logLines -join "`n")
}
$c = ConvertFrom-RulesJson -Json 5
CheckTrue 'ConvertFrom-RulesJson non-string: refused' (($null -eq $c.rules) -and "$($c.error)".StartsWith('not a string')) "$($c.error)"

# The retry: only a rules-bearing first PUT refused with one of the two codes, exactly once.
$conflict = @{ ok = $false; status = 409; body = '{"error":"RuleCatalogConflict","detail":"x"}'; elapsed_ms = 3; error = 'HTTP 409' }
$invalid = @{ ok = $false; status = 400; body = '{"error":"InvalidMaterialPayload"}'; elapsed_ms = 3; error = 'HTTP 400' }
$fail500 = @{ ok = $false; status = 500; body = 'boom'; elapsed_ms = 3; error = 'HTTP 500' }
# An earlier section left a Get-JevMaterial that always answers "none"; this one carries a jev so
# the retry can be shown to keep it.
function Get-JevMaterial {
    param([string]$Project, [string]$ThreadId, [string]$HeadMsgId)
    return @{ jev = [PSCustomObject]@{ should_ask_human = 0.3; rule = 'R1' }; error = $null }
}
foreach ($first in @($conflict, $invalid)) {
    $code = if ($first.status -eq 409) { 'RuleCatalogConflict' } else { 'InvalidMaterialPayload' }
    $r = Invoke-RulesListPush (New-ParkedEnvelope 'pscustomobject' @{ rules_hash = $rulesSha; rules_json = $oneRule }) @($first, $okAnswer)
    Check "retry ($code): two PUTs" 2 $script:putBodies.Count
    $firstBody = $script:putBodies[0] | ConvertFrom-Json
    CheckTrue "retry ($code): first PUT carried rules" ($firstBody.PSObject.Properties.Name -contains 'rules') $script:putBodies[0]
    $expected = ($script:putBodies[0] -replace ',"rules":\[[^\]]*\]', '')
    Check "retry ($code): second body is the first without rules, same key order" $expected $script:putBodies[1]
    Check "retry ($code): rules_hash kept on retry" $rulesSha ($script:putBodies[1] | ConvertFrom-Json).rules_hash
    CheckTrue "retry ($code): jev kept on retry" (($script:putBodies[1] | ConvertFrom-Json).PSObject.Properties.Name -contains 'jev') $script:putBodies[1]
    Check "retry ($code): outcome pushed" 'pushed' $r.outcome
    $logged = $script:logLines -join "`n"
    Check "retry ($code): two log lines" 2 $script:logLines.Count
    CheckTrue "retry ($code): first line names the rejection" ($script:logLines[0] -match "^material push FAILED \(rules rejected: HTTP $($first.status) $code; retrying without rules\): p/T-rl .*rules=sent\(n=1\)") $logged
    CheckTrue "retry ($code): success line says rules=dropped (first_put=...)" ($script:logLines[1] -match "^material push: p/T-rl .*rules=dropped \(first_put=http_$($first.status)/$code\) spawn_blocked=absent \(7 ms\)") $logged
}
# The retry fails too: exactly two PUTs, a FAILED line with first_put= and retry=, outcome missing.
$r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_json = $oneRule }) @($conflict, $fail500)
Check 'retry fails: exactly two PUTs, no third' 2 $script:putBodies.Count
Check 'retry fails: outcome missing' 'missing' $r.outcome
Check 'retry fails: reason is the retry status' 'put_http_500' $r.reason
CheckTrue 'retry fails: FAILED line carries first_put= and retry=' `
    ($script:logLines[1] -match '^material push FAILED \(non-fatal\): p/T-rl .*rules=dropped \(first_put=http_409/RuleCatalogConflict\) retry=http_500 spawn_blocked=absent — HTTP 500') ($script:logLines -join "`n")
# The retry is itself refused with the same code: still no third PUT.
$r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_json = $oneRule }) @($conflict, $conflict)
Check 'retry refused again: exactly two PUTs' 2 $script:putBodies.Count
Check 'retry refused again: outcome missing' 'missing' $r.outcome
# No retry: other failures, or no rules on the first PUT.
foreach ($case in @(
        @{ name = '409 other body'; env = @{ rules_hash = $rulesSha; rules_json = $oneRule }; ans = @{ ok = $false; status = 409; body = '{"error":"Other"}'; elapsed_ms = 1; error = 'HTTP 409' } },
        @{ name = '400 other body'; env = @{ rules_hash = $rulesSha; rules_json = $oneRule }; ans = @{ ok = $false; status = 400; body = '{"error":"BadJev"}'; elapsed_ms = 1; error = 'HTTP 400' } },
        @{ name = '500'; env = @{ rules_hash = $rulesSha; rules_json = $oneRule }; ans = $fail500 },
        @{ name = 'transport error'; env = @{ rules_hash = $rulesSha; rules_json = $oneRule }; ans = @{ ok = $false; status = $null; body = $null; elapsed_ms = 1; error = 'timeout' } },
        @{ name = '409 conflict without rules on the first PUT'; env = @{ rules_hash = $rulesSha }; ans = $conflict },
        @{ name = '400 invalid without rules on the first PUT'; env = @{ rules_hash = $rulesSha }; ans = $invalid }
    )) {
    $r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' $case.env) @($case.ans, $okAnswer)
    Check "no retry: $($case.name) -> one PUT" 1 $script:putBodies.Count
    Check "no retry: $($case.name) -> outcome missing" 'missing' $r.outcome
}

# ===============================================================================================
# T-decision-material-carries-spawn-blocked (Bohr msg-11446 §3/§5, msg-11448 §3/§5): extras.
# spawn_blocked_json -> the body's `spawn_blocked` object (`{}` included), the log token
# spawn_blocked=sent|absent|dropped, no retry of its own, and kept on the rules retry.
# ===============================================================================================
Write-Host ''
Write-Host '--- spawn_blocked on the material PUT ---'
function Get-JevMaterial {
    param([string]$Project, [string]$ThreadId, [string]$HeadMsgId)
    return @{ jev = $null; error = $null }
}
foreach ($shape in @('hashtable', 'pscustomobject')) {
    # Sent: the map goes out as an object, the log counts its entries.
    $r = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ spawn_blocked_json = '{"fermi":"web_ai_chat","sagan":"unknown"}' })
    $json = $script:putBodies[0]
    CheckTrue "${shape}: spawn_blocked sent as an object" ($json -match '"spawn_blocked":\{"fermi":"web_ai_chat","sagan":"unknown"\}') $json
    CheckTrue "${shape}: log says spawn_blocked=sent(n=2)" (($script:logLines -join "`n") -match 'material push: p/T-rl .*spawn_blocked=sent\(n=2\) \(7 ms\)') ($script:logLines -join "`n")
    Check "${shape}: spawn_blocked sent -> outcome pushed" 'pushed' $r.outcome

    # `{}` is a value ("nobody is blocked"), sent as `{}`, never left out.
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ spawn_blocked_json = '{}' })
    $json = $script:putBodies[0]
    CheckTrue "${shape}: {} is sent as {}" ($json -match '"spawn_blocked":\{\}') $json
    CheckTrue "${shape}: {} -> log says spawn_blocked=sent(n=0)" (($script:logLines -join "`n") -match 'spawn_blocked=sent\(n=0\)') ($script:logLines -join "`n")

    # No key -> the field is left out (not null): "not determined" on the receiver.
    $null = Invoke-RulesListPush (New-ParkedEnvelope $shape @{ spawn_blocked_error = 'ValueError: bad mindwire.toml' })
    $json = $script:putBodies[0]
    CheckTrue "${shape}: no spawn_blocked_json -> no spawn_blocked key" (-not ($json -match '"spawn_blocked"')) $json
    CheckTrue "${shape}: no spawn_blocked_json -> log says absent with the CLI's reason" (($script:logLines -join "`n") -match 'spawn_blocked=absent \(spawn_blocked_error: ValueError: bad mindwire\.toml\)') ($script:logLines -join "`n")
}
# Malformed -> dropped (left out), the stage on the log, the PUT still goes out once.
foreach ($case in @(
        @{ name = 'top level array'; json = '[{"fermi":"web_ai_chat"}]'; why = 'top level is not an object' },
        @{ name = 'unparseable'; json = '{"fermi":'; why = 'unparseable' },
        @{ name = 'value is a number'; json = '{"fermi":1}'; why = 'value of fermi is not a non-blank string' },
        @{ name = 'value is blank'; json = '{"fermi":"  "}'; why = 'value of fermi is not a non-blank string' },
        @{ name = 'value is an object'; json = '{"fermi":{"a":"b"}}'; why = 'value of fermi is not a non-blank string' }
    )) {
    $r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ spawn_blocked_json = $case.json })
    CheckTrue "spawn_blocked $($case.name): no spawn_blocked key" (-not ($script:putBodies[0] -match '"spawn_blocked"')) $script:putBodies[0]
    Check "spawn_blocked $($case.name): one PUT" 1 $script:putBodies.Count
    CheckTrue "spawn_blocked $($case.name): log names the stage" (($script:logLines -join "`n") -match ('spawn_blocked=dropped \(wrapper: ' + [regex]::Escape($case.why))) ($script:logLines -join "`n")
}
$f = Get-SpawnBlockedField -Envelope (New-ParkedEnvelope 'hashtable' @{ spawn_blocked_json = 5 })
CheckTrue 'spawn_blocked non-string: dropped' (($null -eq $f.map) -and $f.note.StartsWith('spawn_blocked=dropped (wrapper: not a string')) $f.note

# The magickit fixture's map (tests/fixtures/decision_material_spawn_blocked_v1.json, copied from
# spirrow-magickit) passes the carrier and survives the trip unchanged: shape compatibility only.
$fixturePath = Join-Path $repoRoot 'tests/fixtures/decision_material_spawn_blocked_v1.json'
$fixtureMap = (Get-Content -LiteralPath $fixturePath -Raw -Encoding UTF8 | ConvertFrom-Json).material.spawn_blocked
$fixtureJson = $fixtureMap | ConvertTo-Json -Compress -Depth 4
$f = Get-SpawnBlockedField -Envelope (New-ParkedEnvelope 'pscustomobject' @{ spawn_blocked_json = $fixtureJson })
CheckTrue 'fixture: map is not null' ($null -ne $f.map) $f.note
Check 'fixture: round trip is the same object' $fixtureJson ($f.map | ConvertTo-Json -Compress -Depth 4)

# No retry of its own: a 400 InvalidMaterialPayload on a PUT without `rules` is one PUT (like jev).
$r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ spawn_blocked_json = '{"fermi":"web_ai_chat"}' }) @($invalid, $okAnswer)
Check 'spawn_blocked refused: one PUT, no retry without it' 1 $script:putBodies.Count
Check 'spawn_blocked refused: outcome missing' 'missing' $r.outcome
Check 'spawn_blocked refused: reason put_http_400' 'put_http_400' $r.reason
CheckTrue 'spawn_blocked refused: FAILED line says it was sent' ($script:logLines[0] -match '^material push FAILED \(non-fatal\): p/T-rl .*spawn_blocked=sent\(n=1\) — HTTP 400') ($script:logLines -join "`n")

# The rules retry removes only `rules`: spawn_blocked is kept on the second PUT.
$r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_json = $oneRule; spawn_blocked_json = '{"fermi":"web_ai_chat"}' }) @($conflict, $okAnswer)
Check 'rules retry with spawn_blocked: two PUTs' 2 $script:putBodies.Count
$expected = ($script:putBodies[0] -replace ',"rules":\[[^\]]*\]', '')
Check 'rules retry with spawn_blocked: second body is the first without rules' $expected $script:putBodies[1]
CheckTrue 'rules retry with spawn_blocked: spawn_blocked kept' ($script:putBodies[1] -match '"spawn_blocked":\{"fermi":"web_ai_chat"\}') $script:putBodies[1]
Check 'rules retry with spawn_blocked: outcome pushed' 'pushed' $r.outcome

# The rules retry is itself refused (spawn_blocked stays on it, so it can 400 too): two PUTs only,
# retry=http_400 on the FAILED line, outcome missing.
$r = Invoke-RulesListPush (New-ParkedEnvelope 'hashtable' @{ rules_hash = $rulesSha; rules_json = $oneRule; spawn_blocked_json = '{"fermi":"web_ai_chat"}' }) @($invalid, $invalid)
Check 'rules retry 400 again with spawn_blocked: exactly two PUTs' 2 $script:putBodies.Count
CheckTrue 'rules retry 400 again with spawn_blocked: spawn_blocked on the retry' ($script:putBodies[1] -match '"spawn_blocked"') $script:putBodies[1]
Check 'rules retry 400 again with spawn_blocked: outcome missing' 'missing' $r.outcome
Check 'rules retry 400 again with spawn_blocked: reason put_http_400' 'put_http_400' $r.reason
CheckTrue 'rules retry 400 again with spawn_blocked: FAILED line carries retry=http_400' `
    ($script:logLines[1] -match '^material push FAILED \(non-fatal\): p/T-rl .*rules=dropped \(first_put=http_400/InvalidMaterialPayload\) retry=http_400 spawn_blocked=sent\(n=1\) — HTTP 400') ($script:logLines -join "`n")
function Write-Log { param([string]$Message) }

# ===============================================================================================
# T-discretion-precedents-inject-into-role-turns PR-3 (design rev.1 D-6 / rev.3 Obj-2-2, Bohr
# msg-11551 / msg-11555; magickit A-6 / B-6; Einstein go msg-11983). Switch
# MINDWIRE_MATERIAL_PUT_OPERATOR_WORK: off (default) sends nothing new; on sends the operator-work
# PUT and precedents_hash. A refusal is logged as magickit's only when magickit answered.
# ===============================================================================================
Write-Host ''
Write-Host '--- PR-3: operator-work material PUT and precedents_hash ---'
$script:logLines = New-Object System.Collections.Generic.List[string]
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
function Get-Logged { return ($script:logLines -join "`n") }
$script:jevReturn = @{ jev = $null; error = $null }
# The rules-list section replaced the PUT spy with a queued one; put the plain spy back.
function Invoke-MaterialPut {
    param([string]$Url, [string]$BodyJson, [int]$TimeoutSec = 10)
    $script:materialCallCount++
    $script:materialLastCall = @{ Url = $Url; BodyJson = $BodyJson; TimeoutSec = $TimeoutSec }
    $script:callOrder.Add('material')
    if ($script:materialThrow) { throw $script:materialThrow }
    return $script:materialReturn
}
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }
$pv1 = 'pv1:' + ('b' * 64)
$bare = 'c' * 64
$opFields = [PSCustomObject]@{
    head_msg_id = 'msg-9'; parked_lane = 'operator_work'; operator_task = 'staging の DB を再起動する'
    precedents_state = 'no_source'
}
function Invoke-OpAlert {
    param([hashtable]$Notified = @{}, [string]$Signature = 'operator_work_to_human:msg-9')
    Reset-MaterialSpy
    $script:logLines.Clear()
    $script:opLookupCalls = 0
    Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState $Notified `
        -Key 'p/T-op' -Project 'p' -ThreadId 'T-op' `
        -Signature $Signature -LastMsgId 'msg-9' `
        -StopReason 'operator_work_to_human' -Rounds 0 -RawFallback 'raw ping for T-op'
}

Write-Host '(f) operator work — switch off: nothing new is sent'
foreach ($v in @($null, '', 'off', 'yes', 'true', '1')) {
    $env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = $v
    $script:opLookupReturn = @{ fields = $opFields; skip = $null; error = $null }
    Invoke-OpAlert
    Check "switch off [$v]: no lookup" 0 $script:opLookupCalls
    Check "switch off [$v]: no PUT" 0 $script:materialCallCount
    Check "switch off [$v]: ping is the raw fallback" 'raw ping for T-op' $script:notificationLastMessage
    Check "switch off [$v]: no log line" 0 $script:logLines.Count
}

Write-Host '(f2) operator work — switch on'
foreach ($v in @('on', ' ON ')) {
    $env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = $v
    $script:opLookupReturn = @{ fields = $opFields; skip = $null; error = $null }
    Invoke-OpAlert
    Check "switch on [$v]: looked up once" 1 $script:opLookupCalls
    Check "switch on [$v]: one PUT" 1 $script:materialCallCount
}
$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = 'on'
Check 'on: PUT before the ping' 'material,notification' ($script:callOrder -join ',')
Check 'on: PUT target is the material URL' 'https://example.invalid/v1/decisions/p/T-op/material' $script:materialLastCall.Url
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'on: body keys are exactly head_msg_id, parked_lane, operator_task' 'head_msg_id,parked_lane,operator_task' (@($b.PSObject.Properties.Name) -join ',')
Check 'on: head_msg_id is the head the lookup read' 'msg-9' $b.head_msg_id
Check 'on: parked_lane' 'operator_work' $b.parked_lane
Check 'on: operator_task verbatim' 'staging の DB を再起動する' $b.operator_task
Check 'on: ping is still the raw fallback (no task text)' 'raw ping for T-op' $script:notificationLastMessage
CheckTrue 'on: pushed line' ((Get-Logged) -match '^operator material push: p/T-op head=msg-9 operator_task_chars=19 precedents_hash=absent \(state=no_source\) \(42 ms\)') (Get-Logged)

# Dedup: the same signature pushes nothing and pings nothing the second time.
$notified = @{}
Invoke-OpAlert -Notified $notified
Invoke-OpAlert -Notified $notified
Check 'on, same signature again: no lookup' 0 $script:opLookupCalls
Check 'on, same signature again: no PUT' 0 $script:materialCallCount
Check 'on, same signature again: no ping' 0 $script:notificationCallCount

# A task over A-6's 500 characters is sent whole; magickit's 400 is what the log records.
$long = ('あ' * 499) + '。本番には実行しない'
$script:opLookupReturn = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-9'; parked_lane = 'operator_work'; operator_task = $long }; skip = $null; error = $null }
$script:materialReturn = @{ ok = $false; status = 400; body = '{"error":"InvalidMaterialPayload","detail":"operator_task too long"}'; elapsed_ms = 5; error = 'HTTP 400' }
Invoke-OpAlert
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'over 500: sent whole, not cut' $long $b.operator_task
Check 'over 500: one PUT, no retry' 1 $script:materialCallCount
CheckTrue 'over 500: the line says magickit rejected it, with the HTTP status and the length' `
    ((Get-Logged) -match '^operator material push REJECTED by magickit \(HTTP 400\): p/T-op head=msg-9 operator_task_chars=509 .*InvalidMaterialPayload') (Get-Logged)
Check 'over 500: the ping still fires' 1 $script:notificationCallCount
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
Check 'over 500: outcome rejected' 'rejected' $r.outcome
Check 'over 500: reason names the magickit status' 'magickit_http_400' $r.reason

# 5xx: magickit answered, but did not refuse the material.
$script:materialReturn = @{ ok = $false; status = 503; body = 'busy'; elapsed_ms = 5; error = 'HTTP 503' }
$script:logLines.Clear()
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
Check '5xx: outcome server_error' 'server_error' $r.outcome
CheckTrue '5xx: the line says magickit answered 5xx, not rejected' ((Get-Logged) -match '^operator material push FAILED \(magickit answered HTTP 503\)') (Get-Logged)
CheckTrue '5xx: never called a rejection' (-not ((Get-Logged) -match 'REJECTED')) (Get-Logged)

# Transport failure: no response at all, so never reported as magickit's refusal.
$script:materialReturn = @{ ok = $false; status = $null; body = $null; elapsed_ms = 10000; error = 'HttpRequestException: No such host is known.' }
$script:logLines.Clear()
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
Check 'transport: outcome put_error' 'put_error' $r.outcome
CheckTrue 'transport: the line says no magickit response' ((Get-Logged) -match '^operator material push FAILED \(transport, no magickit response\): .* — HttpRequestException: No such host is known\.') (Get-Logged)
CheckTrue 'transport: never called a rejection' (-not ((Get-Logged) -match 'REJECTED')) (Get-Logged)
$script:materialThrow = 'seam exploded'
$script:logLines.Clear()
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
$script:materialThrow = $null
Check 'throwing PUT seam: outcome put_error' 'put_error' $r.outcome
# PR #730 gate round 2, Obj-2-1: every outcome stays ONE physical line, whatever the diagnostics carry.
$script:materialReturn = @{ ok = $false; status = $null; body = $null; elapsed_ms = 10; error = "HttpRequestException: first`r`nInner: second`nthird" }
$script:logLines.Clear()
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
Check 'one line: multi-line transport error -> one Write-Log call' 1 $script:logLines.Count
CheckTrue 'one line: multi-line transport error -> no line break in the message' (-not ("$($script:logLines[0])" -match "[`r`n]")) "$($script:logLines[0])"
CheckTrue 'one line: multi-line transport error -> text kept' ("$($script:logLines[0])" -match '— HttpRequestException: first Inner: second third — ') "$($script:logLines[0])"
$script:materialReturn = @{ ok = $true; status = 200; body = '{"stored":true,"replaced":false}'; elapsed_ms = 42; error = $null }

# Local stops: no PUT, the line says local.
foreach ($case in @(
        @{ name = 'head is not operator work'; ret = @{ fields = $null; skip = 'head msg-10 is lane=decision, not operator_work'; error = $null }; why = 'head msg-10 is lane=decision, not operator_work' },
        @{ name = 'head unreadable'; ret = @{ fields = $null; skip = $null; error = 'timed out' }; why = 'head unreadable: timed out' },
        @{ name = 'no task in fields'; ret = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-9'; parked_lane = 'operator_work'; operator_task = '' }; skip = $null; error = $null }; why = 'fields carry no operator_task' },
        # PR #730 gate round 1, Obj-1-1: another work-by-hand head arrived between the stop
        # (msg-9, which the ping and the signature describe) and the lookup.
        @{ name = 'head moved'; ret = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-10'; parked_lane = 'operator_work'; operator_task = 'another task' }; skip = $null; error = $null }; why = 'head moved: the stop is on msg-9, the lookup read msg-10' },
        # Obj-1-6: the lane the lookup returned is checked, not assumed.
        @{ name = 'lane not operator_work'; ret = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-9'; parked_lane = 'decision'; operator_task = 'x' }; skip = $null; error = $null }; why = 'fields carry parked_lane=decision, not operator_work' },
        @{ name = 'no head in fields'; ret = @{ fields = [PSCustomObject]@{ operator_task = 'x' }; skip = $null; error = $null }; why = 'fields carry no head_msg_id' }
    )) {
    $script:opLookupReturn = $case.ret
    Invoke-OpAlert
    Check "local [$($case.name)]: no PUT" 0 $script:materialCallCount
    Check "local [$($case.name)]: the ping still fires" 1 $script:notificationCallCount
    CheckTrue "local [$($case.name)]: the line says local and why" `
        ((Get-Logged) -match ('^operator material push skipped \(local\): p/T-op — ' + [regex]::Escape($case.why))) (Get-Logged)
}
# No expected head (an empty LastMsgId): nothing to compare with, so nothing is sent.
$script:opLookupReturn = @{ fields = $opFields; skip = $null; error = $null }
$script:logLines.Clear()
$r = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId ''
Check 'no expected head: outcome skipped' 'skipped' $r.outcome
CheckTrue 'no expected head: logged as local' ((Get-Logged) -match '^operator material push skipped \(local\): p/T-op — no expected head to compare with \(read msg-9\)') (Get-Logged)
function Get-OperatorWorkMaterial { param([string]$Project, [string]$ThreadId) throw 'boom' }
Invoke-OpAlert
Check 'throwing lookup: no PUT' 0 $script:materialCallCount
Check 'throwing lookup: the ping still fires' 1 $script:notificationCallCount
CheckTrue 'throwing lookup: logged as local' ((Get-Logged) -match '^operator material push skipped \(local\): p/T-op — head unreadable: unhandled from Get-OperatorWorkMaterial: boom') (Get-Logged)
function Get-OperatorWorkMaterial { param([string]$Project, [string]$ThreadId) throw "boom`r`n   at line 2`nline 3" }
$script:logLines.Clear()
$null = Push-OperatorWorkMaterial -NotifyState @{} -Key 'p/T-op' -Signature 's' -Project 'p' -ThreadId 'T-op' -ExpectedHeadId 'msg-9'
Check 'one line: multi-line lookup exception -> one Write-Log call' 1 $script:logLines.Count
CheckTrue 'one line: multi-line lookup exception -> no line break in the message' (-not ("$($script:logLines[0])" -match "[`r`n]")) "$($script:logLines[0])"
CheckTrue 'one line: multi-line lookup exception -> logged as local' ("$($script:logLines[0])" -match '^operator material push skipped \(local\): p/T-op — head unreadable: unhandled from Get-OperatorWorkMaterial: boom +at line 2 line 3$') "$($script:logLines[0])"
function Get-OperatorWorkMaterial {
    param([string]$Project, [string]$ThreadId)
    $script:opLookupCalls++
    return $script:opLookupReturn
}
# PR #730 gate round 3, Obj-3-1: an exception escaping Push-OperatorWorkMaterial (here from
# New-MaterialUrl) reaches Send-HumanParkAlert's wrapper-error record, which stays one line,
# and the raw ping still fires.
$script:opLookupReturn = @{ fields = $opFields; skip = $null; error = $null }
$savedNewMaterialUrl = ${function:New-MaterialUrl}
function New-MaterialUrl { param([string]$Project, [string]$ThreadId) throw "invalid configuration`r`nadditional details`nmore" }
Invoke-OpAlert
Set-Item -Path function:New-MaterialUrl -Value $savedNewMaterialUrl
Check 'one line: wrapper error -> no PUT' 0 $script:materialCallCount
Check 'one line: wrapper error -> the ping still fires' 1 $script:notificationCallCount
Check 'one line: wrapper error -> one Write-Log call' 1 $script:logLines.Count
CheckTrue 'one line: wrapper error -> no line break in the message' (-not ("$($script:logLines[0])" -match "[`r`n]")) "$($script:logLines[0])"
CheckTrue 'one line: wrapper error -> text kept' ("$($script:logLines[0])" -match '^operator material push FAILED \(local, wrapper error\): p/T-op — invalid configuration additional details more — ') "$($script:logLines[0])"

# precedents_hash on the operator-work PUT: only the pv1 form is sent.
$script:opLookupReturn = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-9'; parked_lane = 'operator_work'; operator_task = 't'; precedents_state = 'ok'; precedents_hash = $pv1; precedents_injected_hash = $pv1 }; skip = $null; error = $null }
Invoke-OpAlert
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check 'op pv1: precedents_hash sent' $pv1 $b.precedents_hash
Check 'op pv1: no state / injected keys on the wire' 'head_msg_id,parked_lane,operator_task,precedents_hash' (@($b.PSObject.Properties.Name) -join ',')
$script:opLookupReturn = @{ fields = [PSCustomObject]@{ head_msg_id = 'msg-9'; parked_lane = 'operator_work'; operator_task = 't'; precedents_state = 'ok'; precedents_hash = $bare; precedents_injected_hash = $bare }; skip = $null; error = $null }
Invoke-OpAlert
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
CheckTrue 'op bare hex: precedents_hash withheld' (-not ($b.PSObject.Properties.Name -contains 'precedents_hash')) $script:materialLastCall.BodyJson
CheckTrue 'op bare hex: logged as a local withhold' ((Get-Logged) -match 'precedents_hash=withheld \(local: ') (Get-Logged)

Write-Host '(p) Get-PrecedentsHashField'
Check '(p) no marker' 'precedents_hash=absent (state=no_marker)' (Get-PrecedentsHashField -Fields @{}).note
Check '(p) null fields' 'precedents_hash=absent (state=no_marker)' (Get-PrecedentsHashField -Fields $null).note
Check '(p) state without hash' 'precedents_hash=absent (state=no_source)' (Get-PrecedentsHashField -Fields @{ precedents_state = 'no_source' }).note
Check '(p) pv1 sent' $pv1 (Get-PrecedentsHashField -Fields @{ precedents_state = 'ok'; precedents_hash = $pv1 }).hash
CheckTrue '(p) bare hex withheld' ($null -eq (Get-PrecedentsHashField -Fields @{ precedents_hash = $bare }).hash)
CheckTrue '(p) uppercase pv1 withheld' ($null -eq (Get-PrecedentsHashField -Fields @{ precedents_hash = 'pv1:' + ('B' * 64) }).hash)
CheckTrue '(p) trailing newline withheld' ($null -eq (Get-PrecedentsHashField -Fields @{ precedents_hash = "$pv1`n" }).hash)

Write-Host '(p) decision PUT — precedents_hash only while the switch is on'
function Invoke-PrecPush {
    param([hashtable]$Extras)
    Reset-MaterialSpy
    $script:logLines.Clear()
    return Push-DecisionMaterial -NotifyState @{} -Key 'p/T-prec' -Signature 'human:msg-1' `
        -Project 'p' -ThreadId 'T-prec' -StopReason 'human' -Envelope (New-ParkedEnvelope 'hashtable' $Extras)
}
$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = $null
$null = Invoke-PrecPush @{}
$offBaseline = $script:materialLastCall.BodyJson
$offBaselineLog = Get-Logged
$null = Invoke-PrecPush @{ precedents_state = 'ok'; precedents_hash = $pv1; precedents_injected_hash = $pv1 }
Check '(p) switch off: body is byte-identical with or without precedents extras' $offBaseline $script:materialLastCall.BodyJson
Check '(p) switch off: log line identical too' $offBaselineLog (Get-Logged)
CheckTrue '(p) switch off: log line has no precedents token' (-not ((Get-Logged) -match 'precedents_hash')) (Get-Logged)
$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = 'on'
$null = Invoke-PrecPush @{ precedents_state = 'ok'; precedents_hash = $pv1; precedents_injected_hash = $pv1 }
$b = $script:materialLastCall.BodyJson | ConvertFrom-Json
Check '(p) switch on: pv1 hash sent' $pv1 $b.precedents_hash
CheckTrue '(p) switch on: state / injected never on the wire' (-not ($script:materialLastCall.BodyJson -match 'precedents_state|precedents_injected_hash')) $script:materialLastCall.BodyJson
CheckTrue '(p) switch on: log says sent' ((Get-Logged) -match 'material push: p/T-prec .*spawn_blocked=absent precedents_hash=sent \(42 ms\)') (Get-Logged)
$null = Invoke-PrecPush @{}
Check '(p) switch on, no marker: body same as switch off' $offBaseline $script:materialLastCall.BodyJson
CheckTrue '(p) switch on, no marker: log says absent (state=no_marker)' ((Get-Logged) -match 'precedents_hash=absent \(state=no_marker\)') (Get-Logged)
$null = Invoke-PrecPush @{ precedents_state = 'ok'; precedents_hash = $bare; precedents_injected_hash = $bare }
Check '(p) switch on, bare hex: body same as switch off' $offBaseline $script:materialLastCall.BodyJson
$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK = $null

Write-Host 'Get-OperatorWorkMaterial (real) — argv and output parsing'
$OperatorMaterialProbeTimeoutSeconds = 5
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": {"head_msg_id": "msg-9", "parked_lane": "operator_work", "operator_task": "\u518d\u8d77\u52d5"}}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: argv runs the module' '-m spirrow_mindwire.decision_request.operator_material --project p --thread-id T-a' ($script:probeArgs -join ' ')
Check 'real op: task decoded' '再起動' $g.fields.operator_task
CheckTrue 'real op: no error, no skip' (($null -eq $g.error) -and ($null -eq $g.skip))
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"skip": "head msg-10 is lane=decision, not operator_work"}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: skip carried' 'head msg-10 is lane=decision, not operator_work' $g.skip
$script:probeReturn = @{ ok = $false; timedOut = $true; code = $null; stdout = ''; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: timeout -> error' 'timed out' $g.error
$script:probeReturn = @{ ok = $false; timedOut = $false; code = 1; stdout = ''; stderr = 'operator_material: thread unreadable: X'; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
CheckTrue 'real op: exit 1 -> error with stderr' ("$($g.error)" -match '^exit 1 — operator_material: thread unreadable') "$($g.error)"
# PR #730 gate round 1, Obj-1-2: an ISO-8601-looking task stays the text the head carries.
foreach ($iso in @('2026-12-22T09:00:00Z', '2026-12-22', '2026-12-22T09:00:00+09:00')) {
    $script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = ('{"fields": {"head_msg_id": "msg-9", "parked_lane": "operator_work", "operator_task": "' + $iso + '"}}'); stderr = ''; error = $null }
    $g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
    CheckTrue "real op: ISO timestamp task kept verbatim [$iso] (a string)" ($g.fields.operator_task -is [string]) "$($g.fields.operator_task.GetType().Name)"
    Check "real op: ISO timestamp task kept verbatim [$iso]" $iso $g.fields.operator_task
}
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = ''; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: empty -> error' 'output empty' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '[1]'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: not an object -> error' 'output is not a JSON object' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = 'nope'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: unparseable -> error' 'output unparseable' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"other": 1}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: neither key -> error' 'output has neither fields nor skip' $g.error
# PR #730 gate round 2, Obj-2-3: only the narrow protocol is accepted (string-or-null fields, a string skip).
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": {"head_msg_id": "msg-9", "operator_task": 5}}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: non-string field -> error' 'fields.operator_task is not a string' $g.error
CheckTrue 'real op: non-string field -> no fields' ($null -eq $g.fields)
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": {"head_msg_id": "msg-9", "precedents_hash": null}}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
CheckTrue 'real op: null field accepted as $null' (($null -eq $g.error) -and ($null -eq $g.fields.precedents_hash) -and ($g.fields.head_msg_id -eq 'msg-9'))
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": [1]}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: fields not an object -> error' 'fields is not a JSON object' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"skip": 3}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: skip not a string -> error' 'skip is not a string' $g.error
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": null, "skip": "s"}'; stderr = ''; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
Check 'real op: null fields falls through to skip' 's' $g.skip
# PR #730 gate round 3, Obj-3-2: Parse accepts an escaped unpaired surrogate; GetString() throws.
$script:probeReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = '{"fields": {"head_msg_id": "msg-9", "operator_task": "\uD800"}}'; stderr = ''; error = $null }
$g = $null
try { $g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'; $threw = $false } catch { $threw = $true }
CheckTrue 'real op: unpaired surrogate -> does not throw' (-not $threw)
Check 'real op: unpaired surrogate -> output unparseable' 'output unparseable' $g.error
CheckTrue 'real op: unpaired surrogate -> no fields' ($null -eq $g.fields)
# PR #730 gate round 2, Obj-2-1: a multi-line stderr (a traceback) becomes one line in the error.
$script:probeReturn = @{ ok = $false; timedOut = $false; code = 1; stdout = ''; stderr = "Traceback (most recent call last):`r`n  File `"x.py`", line 1`n`u{2028}ValueError: boom`n"; error = $null }
$g = & $script:realGetOperatorWorkMaterial -Project 'p' -ThreadId 'T-a'
CheckTrue 'one line: multi-line stderr -> error has no line break' (-not ("$($g.error)" -match "[`r`n`u{0085}`u{2028}`u{2029}]")) "$($g.error)"
CheckTrue 'one line: multi-line stderr -> text kept' ("$($g.error)" -match '^exit 1 — Traceback \(most recent call last\): +File "x\.py", line 1 ValueError: boom$') "$($g.error)"
Check 'one line: ConvertTo-SingleLogLine' 'a b c d e' (ConvertTo-SingleLogLine "a`r`nb`nc`u{0085}d`u{2028}`u{2029}e")
function Write-Log { param([string]$Message) }

# --- refer-back tick (PR-C rev.5, msg-14333; Einstein round 34 Obj-34-3) ------------------------
# The wrapper runs the tick once per sweep after the composer step. Lifted from the AST like the
# rest; Invoke-ReferBackTickCli is the seam, stubbed so uv never runs. The Python side pins the
# tick's own contract (tests/test_refer_back_tick.py: off creates no DB file, '5' is NotWired).
foreach ($name in @('Invoke-ReferBackTickStep')) {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in wrapper: $name" }
    Invoke-Expression $fn.Extent.Text
}
$script:DecisionComposerPromptVersion = '3'
$script:logLines = [System.Collections.Generic.List[string]]::new()
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
$script:tickCalls = [System.Collections.Generic.List[hashtable]]::new()
$script:tickReturn = $null
$script:tickThrow = $false
function Invoke-ReferBackTickCli {
    param([string]$StateDir, [string]$PromptVersion = $DecisionComposerPromptVersion, [int]$TimeoutSeconds = 60)
    $script:tickCalls.Add(@{ StateDir = $StateDir; PromptVersion = $PromptVersion })
    if ($script:tickThrow) { throw [System.IO.IOException]::new('secret detail') }
    return $script:tickReturn
}

# The argv itself is pinned against the module's --help by tests/test_bounded_probe_cli_contract.py.

# Off, no DB, an unhandled parked thread: the composer is called as before, then the tick runs once
# with the off value, and its summary is one log line.
$script:composerCallCount = 0
$script:composerReturn = @{ ok = $false; envelope = $null; error = 'stub' }
$tickNotify = @{}
Send-HumanParkAlert -PendingDecisionsState @{} -NotifyState $tickNotify -Key 'p/T-tick' `
    -Project 'p' -ThreadId 'T-tick' -Signature 'sig-tick' -LastMsgId 'msg-1' `
    -StopReason 'next_human' -Rounds 1 -RawFallback 'raw ping'
$script:tickReturn = @{ ok = $true; exitCode = 0; error = $null;
    summary = [pscustomobject]@{ enabled = $false; result = 'ok'; error_class = $null; counts = [pscustomobject]@{}; entries = @() } }
Invoke-ReferBackTickStep -StateDir 'C:\d\state'
CheckTrue 'refer-back tick: composer still called before the tick' ($script:composerCallCount -ge 1) "$($script:composerCallCount)"
Check 'refer-back tick: ran once' 1 $script:tickCalls.Count
Check 'refer-back tick: off value passed' '3' $script:tickCalls[0].PromptVersion
CheckTrue 'refer-back tick: summary logged' ($script:logLines -match '^refer-back tick: exit=0 result=ok enabled=False').Count "$($script:logLines -join ' || ')"

# NotWired (exit 2) and a throwing seam: logged, never thrown, no message text in the log.
$script:logLines.Clear()
$script:tickReturn = @{ ok = $false; exitCode = 2; error = $null;
    summary = [pscustomobject]@{ enabled = $true; result = 'error'; error_class = 'NotWired'; counts = [pscustomobject]@{}; entries = @() } }
$threw = $false
try { Invoke-ReferBackTickStep -StateDir 'C:\d\state' -PromptVersion '5' } catch { $threw = $true }
CheckTrue 'refer-back tick: NotWired does not throw' (-not $threw) ''
CheckTrue 'refer-back tick: NotWired logged' ($script:logLines -match 'exit=2 result=error enabled=True error_class=NotWired').Count "$($script:logLines -join ' || ')"
$script:logLines.Clear()
$script:tickThrow = $true
$threw = $false
try { Invoke-ReferBackTickStep -StateDir 'C:\d\state' } catch { $threw = $true }
$script:tickThrow = $false
CheckTrue 'refer-back tick: wrapper error does not throw' (-not $threw) ''
CheckTrue 'refer-back tick: wrapper error logged by class only' (($script:logLines -match 'FAILED \(wrapper error\) IOException').Count -and -not ($script:logLines -match 'secret detail').Count) "$($script:logLines -join ' || ')"
# The wrapper calls the step exactly once, in the production sweep block, after its last
# Save-JsonState and outside any loop or function (PR #770 gate round 1, objection 4).
$tickCallSites = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-ReferBackTickStep' }, $true))
Check 'refer-back tick: one call site in the wrapper' 1 @($tickCallSites).Count
$site = $tickCallSites[0]
$enclosing = @()
for ($n = $site.Parent; $null -ne $n; $n = $n.Parent) {
    if ($n -is [System.Management.Automation.Language.LoopStatementAst] -or
        $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -or
        $n -is [System.Management.Automation.Language.ScriptBlockExpressionAst]) { $enclosing += $n.GetType().Name }
}
Check 'refer-back tick: call site is not inside a loop, function or script block' '' ($enclosing -join ',')
$siteBlock = $site.Parent.Parent
$saves = @($siteBlock.Statements | Where-Object { $_.Extent.Text -match '^Save-JsonState\b' })
CheckTrue 'refer-back tick: same block holds the sweep saves' ($saves.Count -ge 3) "$($saves.Count)"
CheckTrue 'refer-back tick: call site is after every save in its block' (@($saves | Where-Object { $_.Extent.StartOffset -gt $site.Extent.StartOffset }).Count -eq 0 -and $saves.Count -gt 0) ''
$parkCalls = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Send-HumanParkAlert' }, $true) |
    Where-Object { $_.Extent.StartOffset -gt $site.Extent.StartOffset })
Check 'refer-back tick: no Send-HumanParkAlert call after the tick' 0 $parkCalls.Count

# The real adapter (objection 4): Invoke-ReferBackTickCli through the real Invoke-BoundedUvProbe,
# with a fake launcher (pwsh -File) in place of uv, for a hung child, malformed output and a summary.
Remove-Item Function:\Invoke-ReferBackTickCli -ErrorAction SilentlyContinue
foreach ($name in @('Get-BoundedProbeCommandLine', 'Invoke-BoundedUvProbe', 'Get-ProbeJsonLine', 'Invoke-ReferBackTickCli')) {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in wrapper: $name" }
    Invoke-Expression $fn.Extent.Text
}
$ProbeKillGraceMs = 3000
$ReferBackTickTimeoutSeconds = 60
$tickScratch = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-refer-tick-test-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tickScratch | Out-Null
$repoRoot = $tickScratch
$pwshExe = (Get-Process -Id $PID).Path
try {
    # Each fake script ignores the tick's argv ('-m ... --prompt-version V') and plays one child.
    $hang = Join-Path $tickScratch 'hang.ps1'
    Set-Content -LiteralPath $hang -Value 'Start-Sleep -Seconds 120'
    $junk = Join-Path $tickScratch 'junk.ps1'
    Set-Content -LiteralPath $junk -Value "Write-Output 'Traceback: not json'; exit 1"
    $good = Join-Path $tickScratch 'good.ps1'
    Set-Content -LiteralPath $good -Value "Write-Output 'uv noise'; Write-Output '{`"enabled`": false, `"result`": `"ok`", `"error_class`": null, `"counts`": {}, `"entries`": []}'"

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 3 -Launcher @($pwshExe, '-NoProfile', '-NonInteractive', '-File', $hang)
    $sw.Stop()
    CheckTrue 'refer-back tick adapter: hung child is bounded' ($sw.Elapsed.TotalSeconds -lt 30) "$($sw.Elapsed.TotalSeconds)s"
    Check 'refer-back tick adapter: hung child -> not ok' $false $r.ok
    Check 'refer-back tick adapter: hung child -> timeout reported' 'timed out after 3s' $r.error

    $r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 30 -Launcher @($pwshExe, '-NoProfile', '-NonInteractive', '-File', $junk)
    Check 'refer-back tick adapter: malformed output -> not ok' $false $r.ok
    Check 'refer-back tick adapter: malformed output -> no summary line' 'no summary line' $r.error
    Check 'refer-back tick adapter: malformed output -> exit code kept' 1 $r.exitCode

    $r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 30 -Launcher @($pwshExe, '-NoProfile', '-NonInteractive', '-File', $good)
    Check 'refer-back tick adapter: summary -> ok' $true $r.ok
    Check 'refer-back tick adapter: summary parsed' 'ok' "$($r.summary.result)"

    # And the step on top of the real adapter: a hung child is one log line, never a throw.
    $script:logLines.Clear()
    $realTickCli = ${function:Invoke-ReferBackTickCli}
    $script:hangLauncher = @($pwshExe, '-NoProfile', '-NonInteractive', '-File', $hang)
    function Invoke-ReferBackTickCli {
        param([string]$StateDir, [string]$PromptVersion = '3')
        & $realTickCli -StateDir $StateDir -PromptVersion $PromptVersion -TimeoutSeconds 3 -Launcher $script:hangLauncher
    }
    $threw = $false
    try { Invoke-ReferBackTickStep -StateDir 'C:\d\state' }
    catch { $threw = $true }
    finally { ${function:Invoke-ReferBackTickCli} = $realTickCli }
    CheckTrue 'refer-back tick adapter: step over a hung child does not throw' (-not $threw) ''
    CheckTrue 'refer-back tick adapter: step logs the timeout' ($script:logLines -match '^refer-back tick: exit= result=error error=timed out after 3s$').Count "$($script:logLines -join ' || ')"
}
finally {
    Remove-Item -LiteralPath $tickScratch -Recurse -Force -ErrorAction SilentlyContinue
}

# Gate PR-b2 r1 #6: the default branch (no -Launcher) with a stubbed Invoke-DaemonPythonBounded:
# the forwarded arguments, timeout and label, and the mapping of a summary, malformed output, a
# timeout and a refused start.
$daemonLayout = @{ Root = 'C:\fake-daemon' }
$repoRoot = 'C:\fake-repo'
$script:dpCalls = New-Object System.Collections.Generic.List[object]
$script:dpReturn = $null
function Invoke-DaemonPythonBounded {
    param($Layout, [string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label, [string]$WorkingDirectory, [scriptblock]$Log)
    $script:dpCalls.Add(@{ Layout = $Layout; Arguments = $Arguments; TimeoutSeconds = $TimeoutSeconds; Label = $Label; WorkingDirectory = $WorkingDirectory })
    return $script:dpReturn
}
$okSummary = '{"enabled": false, "result": "ok", "error_class": null, "counts": {}, "entries": []}'
$script:dpReturn = @{ ok = $true; timedOut = $false; code = 0; stdout = "noise`n$okSummary"; stderr = ''; error = $null }
$r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 42
$c0 = $script:dpCalls[0]
Check 'refer-back tick default: one daemon call' 1 $script:dpCalls.Count
Check 'refer-back tick default: arguments forwarded' '-m|spirrow_mindwire.decision_request.refer_back_tick|--state-dir|C:\d\state|--prompt-version|3' ($c0.Arguments -join '|')
Check 'refer-back tick default: timeout, label, layout, cwd forwarded' "42|refer-back-tick|C:\fake-daemon|C:\fake-repo" "$($c0.TimeoutSeconds)|$($c0.Label)|$($c0.Layout.Root)|$($c0.WorkingDirectory)"
Check 'refer-back tick default: summary -> ok' $true $r.ok
Check 'refer-back tick default: summary parsed' 'ok' "$($r.summary.result)"
$script:dpReturn = @{ ok = $true; timedOut = $false; code = 1; stdout = 'Traceback: not json'; stderr = ''; error = $null }
$r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 42
Check 'refer-back tick default: malformed output -> not ok, no summary line, exit kept' 'False|no summary line|1' "$($r.ok)|$($r.error)|$($r.exitCode)"
$script:dpReturn = @{ ok = $false; timedOut = $true; code = $null; stdout = ''; stderr = ''; error = 'bounded run timed out' }
$r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 42
Check 'refer-back tick default: timeout -> not ok, timeout reported' 'False|timed out after 42s' "$($r.ok)|$($r.error)"
$script:dpReturn = @{ ok = $false; timedOut = $false; code = $null; stdout = ''; stderr = ''; error = 'daemon python not started [update-marker-present]: an earlier update did not finish' }
$r = Invoke-ReferBackTickCli -StateDir 'C:\d\state' -PromptVersion '3' -TimeoutSeconds 42
Check 'refer-back tick default: refused start -> not ok, refusal reason kept' 'False|daemon python not started [update-marker-present]: an earlier update did not finish' "$($r.ok)|$($r.error)"
Remove-Item Function:\Invoke-DaemonPythonBounded -ErrorAction SilentlyContinue
function Write-Log { param([string]$Message) }

Write-Host ''
if ($script:failures -gt 0) {
    Write-Host "decision-composer wiring: $($script:failures) check(s) FAILED"
    exit 1
}
Write-Host 'decision-composer wiring: all checks passed'
exit 0
