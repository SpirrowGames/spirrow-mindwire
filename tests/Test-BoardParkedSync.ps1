# Board parked index sync (T-human-parked-threads-do-not-reach-the-todo-board, Bohr msg-10170 r2).
#
# What this file pins (the thread's W1-W6, plus the wiring):
#   W1  a PUT that fails (404) is retried on the next tick with no change to the set, and succeeds
#   W2  a complete read with no parked row PUTs `rows: []`
#   W3  any fetch-failure row -> no PUT, the failure count goes up; so does the wrapper's __probe__ row
#   W4  only `timestamp unreadable` rows -> PUT, that row's last_msg_at is null
#   W5  a failed PUT never throws (fail-open); the count goes up and returns to 0 on success; the
#       digest shows the ⚠ line while it is non-zero and nothing once it is 0
#   W6  each row carries exactly the five contract keys, never operator_task / jev_line
#   +   the body envelope (schema, scope, stale_after_seconds = 3 x tick interval), the URL encoding,
#       state pruning, the project set, the wrapper-level one-to-zero candidate transition (PR #617
#       gate round 1), the state-file path, and the wrapper wiring incl. the digest ⚠ lines
#
# Repo convention: plain pwsh with a Check helper, not Pester.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/BoardParkedSync.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

$script:logs = @()
function Write-Log { param([string]$Message) $script:logs += $Message }

# A fake PUT seam: answers from a queue of statuses (0 = transport error), records every call.
$script:calls = @()
$script:answers = @()
$fakePut = {
    param($u, $b)
    $script:calls += , @{ url = $u; body = $b }
    $st = if ($script:answers.Count -gt 0) { $script:answers[0] } else { 200 }
    if ($script:answers.Count -gt 0) { $script:answers = @($script:answers | Select-Object -Skip 1) }
    if ($st -eq 0) { return @{ ok = $false; status = $null; error = 'HttpRequestException: refused' } }
    return @{ ok = ($st -ge 200 -and $st -lt 300); status = $st; error = $null }
}
function Reset-Fake { param([int[]]$Answers = @()) $script:calls = @(); $script:answers = $Answers; $script:logs = @() }

function New-Row {
    param([string]$Tid, [string]$Head, [string]$Lane = 'decision', $LastMsgAt = '2026-11-29T00:00:00Z')
    return [PSCustomObject]@{
        key = "p1/$Tid"; project = 'p1'; thread_id = $Tid; head_msg_id = $Head; token = 'human'
        lane = $Lane; operator_task = 'secret free text'; protocol_violation = $false
        last_msg_at = $LastMsgAt; jev_ask_score = 0.9; jev_line = 'jev free text'
        # T-discretion-precedents-inject-into-role-turns PR-3: the precedents keys of the material
        # PUT must not ride along on the parked index either (W6 stays five keys).
        precedents_state = 'ok'; precedents_hash = ('a' * 64); precedents_injected_hash = ('b' * 64)
    }
}
$base = 'http://board.example:8000/'
$now1 = '2026-11-29T01:00:00Z'
$now2 = '2026-11-29T01:01:00Z'

# --- envelope and URL ---------------------------------------------------------------------------
Check 'url: same /v1/decisions base, project escaped' ((New-ParkedIndexUrl -BaseUrl $base -Project 'spirrow mindwire') -eq 'http://board.example:8000/v1/decisions/spirrow%20mindwire/parked')
Check 'stale_after_seconds is 3 x tick interval' ($BoardParkedStaleAfterSeconds -eq 3 * $BoardParkedTickIntervalSeconds)
$probe = @{ parked = @((New-Row 'T-a' 'msg-1'), (New-Row 'T-b' 'msg-2' 'operator_work')); errors = @(); polled = 2 }
$body = New-ParkedIndexBody -Probe $probe -GeneratedAt $now1 | ConvertFrom-Json
Check 'body: schema 1' ($body.schema -eq 1)
Check 'body: scope sweep-candidates' ($body.scope -eq 'sweep-candidates')
Check 'body: generated_at passes through' ("$($body.generated_at)" -eq $now1 -or ([datetime]$body.generated_at).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') -eq $now1)
Check 'body: stale_after_seconds' ($body.stale_after_seconds -eq $BoardParkedStaleAfterSeconds)
Check 'body: rows in order' ($body.rows.Count -eq 2 -and $body.rows[0].thread_id -eq 'T-a' -and $body.rows[1].lane -eq 'operator_work')

# --- W6: five keys only -------------------------------------------------------------------------
$keysOk = $true
foreach ($r in @($body.rows)) {
    $names = @($r.PSObject.Properties.Name)
    if (($names -join ',') -ne ($BoardParkedRowKeys -join ',')) { $keysOk = $false }
}
Check 'W6: each row carries exactly the five contract keys' $keysOk
$rawBody = New-ParkedIndexBody -Probe $probe -GeneratedAt $now1
Check 'W6: no free text on the wire' (-not $rawBody.Contains('secret free text') -and -not $rawBody.Contains('jev free text'))
Check 'W6: no precedents key on the wire (PR-3)' (-not $rawBody.Contains('precedents'))

# --- W2: complete and empty -> rows [] ----------------------------------------------------------
Reset-Fake
$state = @{}
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe @{ parked = @(); errors = @(); polled = 3 } -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W2: empty complete read is PUT' ($r.outcome -eq 'pushed' -and $script:calls.Count -eq 1)
Check 'W2: body carries rows: []' ($script:calls[0].body.Contains('"rows":[]'))
Check 'W2: success recorded' ($state['p1'].failures -eq 0 -and $state['p1'].last_success_at -eq $now1)

# --- W1: 404 then 200, same set -----------------------------------------------------------------
Reset-Fake -Answers @(404, 200)
$state = @{}
$r1 = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now1 -Put $fakePut
$r2 = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now2 -Put $fakePut
Check 'W1: first tick 404 is put_failed' ($r1.outcome -eq 'put_failed' -and $r1.reason -eq 'put_http_404')
Check 'W1: second tick re-sends the unchanged set' ($script:calls.Count -eq 2 -and $script:calls[0].body.Contains('T-a') -and $script:calls[1].body.Contains('T-a'))
Check 'W1: second tick succeeds and resets the count' ($r2.outcome -eq 'pushed' -and $state['p1'].failures -eq 0)
Check 'W1: recovery is logged' (($script:logs -join "`n") -like '*board parked sync recovered `[p1`]*after 1 failed tick*')

# --- W3: a fetch failure -> no PUT --------------------------------------------------------------
Reset-Fake
$state = @{}
$partial = @{ parked = @((New-Row 'T-a' 'msg-1')); errors = @([PSCustomObject]@{ project = 'p1'; thread_id = 'T-c'; reason = 'chatroom_get_thread failed: 502' }); polled = 2 }
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $partial -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W3: incomplete read is not PUT' ($r.outcome -eq 'incomplete' -and $script:calls.Count -eq 0)
Check 'W3: count goes up' ($state['p1'].failures -eq 1)
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $partial -BaseUrl $base -NowIso $now2 -Put $fakePut
Check 'W3: count keeps going up across ticks' ($state['p1'].failures -eq 2 -and $script:calls.Count -eq 0)
Check 'W3: the reason names the thread' ("$($state['p1'].reason)" -like '*T-c*chatroom_get_thread failed*')
Reset-Fake
$state = @{}
$whole = @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = 'timed out after 120s (process tree killed)' }); polled = 0 }
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $whole -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W3: a whole-poll failure is not read as zero rows' ($r.outcome -eq 'incomplete' -and $script:calls.Count -eq 0)
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $null -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W3: a missing probe result is incomplete' ($r.outcome -eq 'incomplete' -and $script:calls.Count -eq 0)

# --- W4: timestamp unreadable only -> PUT, last_msg_at null -------------------------------------
Reset-Fake
$state = @{}
$tsOnly = @{ parked = @((New-Row 'T-a' 'msg-1' 'decision' $null)); errors = @([PSCustomObject]@{ project = 'p1'; thread_id = 'T-a'; reason = 'timestamp unreadable: missing' }); polled = 1 }
$r = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $tsOnly -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W4: timestamp-unreadable-only read is PUT' ($r.outcome -eq 'pushed' -and $script:calls.Count -eq 1)
$sent = $script:calls[0].body | ConvertFrom-Json
Check 'W4: that row is sent with last_msg_at null' ($sent.rows.Count -eq 1 -and $null -eq $sent.rows[0].last_msg_at -and $script:calls[0].body.Contains('"last_msg_at":null'))

# --- W5: fail-open, counter, digest -------------------------------------------------------------
Reset-Fake -Answers @(0, 500, 200)
$state = @{}
$threw = $false
try {
    $a = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now1 -Put $fakePut
    $b = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now2 -Put $fakePut
}
catch { $threw = $true }
Check 'W5: failed PUTs do not throw' (-not $threw)
Check 'W5: transport error and 500 both count' ($a.outcome -eq 'put_failed' -and $b.outcome -eq 'put_failed' -and $state['p1'].failures -eq 2)
Check 'W5: transport error reason' ("$($a.reason)" -like 'put_error: *refused*')
$throwing = { param($u, $b) throw 'boom' }
$c = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now2 -Put $throwing
Check 'W5: a seam that throws is still fail-open' ($c.outcome -eq 'put_failed' -and $state['p1'].failures -eq 3)
$lines = @(Get-BoardParkedSyncDigestLines -State $state)
Check 'W5: digest shows the ⚠ line with the count' ($lines.Count -eq 1 -and $lines[0] -like '⚠ board 同期失敗: p1 3 tick*')
Check 'W5: never-synced project says 未同期' ($lines[0] -like '*未同期*')
$d = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe $probe -BaseUrl $base -NowIso $now2 -Put $fakePut
Check 'W5: success resets the count to 0' ($d.outcome -eq 'pushed' -and $state['p1'].failures -eq 0)
Check 'W5: digest is quiet once synced' (@(Get-BoardParkedSyncDigestLines -State $state).Count -eq 0)
$state['p2'] = @{ failures = 1; reason = 'put_http_404'; last_success_at = $now1 }
$lines = @(Get-BoardParkedSyncDigestLines -State $state)
Check 'W5: a previously-synced project shows its last sync' ($lines.Count -eq 1 -and $lines[0] -like "*p2 1 tick (最終同期 $now1; put_http_404)*")
# State re-read from disk comes back as PSCustomObject entries.
$disk = @{ p3 = ([PSCustomObject]@{ failures = 4; reason = 'x'; last_success_at = $null }) }
Check 'W5: digest reads a re-loaded (PSCustomObject) entry' (@(Get-BoardParkedSyncDigestLines -State $disk)[0] -like '*p3 4 tick*')
Reset-Fake -Answers @(500)
$r = Invoke-ParkedIndexSync -State $disk -Project 'p3' -Probe $probe -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'W5: count continues from a re-loaded entry' ($disk['p3'].failures -eq 5)

# --- state pruning and the project set (PR #617 gate round 1, objection 2) -----------------------
$st = @{ p1 = @{ failures = 0; rows = 0 }; gone = @{ failures = 0; rows = 0 }; failing = @{ failures = 9; rows = 0 }; shown = @{ failures = 0; rows = 2 } }
Limit-BoardSyncState -State $st -Keep @('p1')
Check 'prune: a kept project stays' ($st.ContainsKey('p1'))
Check 'prune: an unkept project with nothing on the board is dropped' (-not $st.ContainsKey('gone'))
Check 'prune: an unkept project whose sync is failing stays (retried)' ($st.ContainsKey('failing'))
Check 'prune: an unkept project whose board still shows rows stays' ($st.ContainsKey('shown'))
$disk = @{ old = ([PSCustomObject]@{ failures = 0; reason = $null; last_success_at = $now1 }) }
Limit-BoardSyncState -State $disk -Keep @()
Check 'prune: a re-loaded entry without rows reads as 0' (-not $disk.ContainsKey('old'))
$set = Get-BoardParkedSyncProjects -Polled @('p1') -Configured @('p2', '') -State @{ p3 = @{ failures = 0 } }
Check 'project set: polled + configured + state, blanks dropped' (($set -join ',') -eq 'p1,p2,p3')
Reset-Fake
$state = @{}
$null = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe @{ parked = @((New-Row 'T-a' 'msg-1')); errors = @(); polled = 1 } -BaseUrl $base -NowIso $now1 -Put $fakePut
Check 'state records the rows the board accepted' ($state['p1'].rows -eq 1)
Reset-Fake -Answers @(404)
$null = Invoke-ParkedIndexSync -State $state -Project 'p1' -Probe @{ parked = @(); errors = @(); polled = 0 } -BaseUrl $base -NowIso $now2 -Put $fakePut
Check 'a failed PUT keeps the last accepted row count' ($state['p1'].rows -eq 1 -and $state['p1'].failures -eq 1)

# --- wrapper level: a project goes from one candidate to none --------------------------------------
# Lifts the wrapper's own Invoke-ParkedHumansPollAndSync and Invoke-ParkedHumansProbe from its AST.
$sweepScript = Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1'
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw 'deploy/run-conductor-scheduled.ps1 does not parse' }
$functions = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in @('Invoke-ParkedHumansPollAndSync', 'Invoke-ParkedHumansProbe')) {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
# Tick 1: p1 has one candidate parked on a human (the probe is stubbed: no uv run in a unit test).
$stubProbe = {
    param($p, $c, $h, $x)
    if (@($c | Where-Object { $_.project -eq $p }).Count -eq 0) { return @{ parked = @(); errors = @(); polled = 0 } }
    return @{ parked = @((New-Row 'T-a' 'msg-1')); errors = @(); polled = 1 }
}
Reset-Fake
$syncState = @{}
$cands1 = @([PSCustomObject]@{ key = 'p1/T-a'; project = 'p1'; thread_id = 'T-a' })
$t1 = Invoke-ParkedHumansPollAndSync -Candidates $cands1 -HeadsByProject @{} -ExtraThreads @() -ConfiguredProjects @() `
    -SyncState $syncState -BaseUrl $base -Probe $stubProbe -Put $fakePut
Check 'transition tick 1: p1 PUT with its one row' ($script:calls.Count -eq 1 -and @(($script:calls[0].body | ConvertFrom-Json).rows).Count -eq 1 -and $t1.parked.Count -eq 1)
# Tick 2: p1 has no candidate and is not configured. The wrapper's REAL probe runs (it answers a
# project with no candidate without starting uv), and the board must get p1's empty replacement.
Reset-Fake
$t2 = Invoke-ParkedHumansPollAndSync -Candidates @() -HeadsByProject @{} -ExtraThreads @() -ConfiguredProjects @() `
    -SyncState $syncState -BaseUrl $base -Put $fakePut
$p1Calls = @($script:calls | Where-Object { $_.url -like '*/v1/decisions/p1/parked' })
Check 'transition tick 2: p1 still gets a PUT' ($p1Calls.Count -eq 1) "calls=$($script:calls.Count)"
Check 'transition tick 2: the PUT is the empty replacement' ($p1Calls.Count -eq 1 -and ($p1Calls[0].body -match '"rows":\[\]'))
Check 'transition tick 2: nothing parked is reported' (@($t2.parked).Count -eq 0 -and @($t2.errors).Count -eq 0)
Check 'transition tick 2: the cleared, unconfigured project leaves the state' (-not $syncState.ContainsKey('p1'))
Reset-Fake
$null = Invoke-ParkedHumansPollAndSync -Candidates @() -HeadsByProject @{} -ConfiguredProjects @() -SyncState $syncState -BaseUrl $base -Put $fakePut
Check 'transition tick 3: a cleared project is not PUT again' ($script:calls.Count -eq 0)
# A failing clearing PUT is retried on the next tick.
$syncState = @{}
Reset-Fake
$null = Invoke-ParkedHumansPollAndSync -Candidates $cands1 -HeadsByProject @{} -SyncState $syncState -BaseUrl $base -Probe $stubProbe -Put $fakePut
Reset-Fake -Answers @(503)
$null = Invoke-ParkedHumansPollAndSync -Candidates @() -HeadsByProject @{} -SyncState $syncState -BaseUrl $base -Put $fakePut
Check 'failed clear: the entry stays with its rows and a failure' ($syncState.ContainsKey('p1') -and $syncState['p1'].failures -eq 1 -and $syncState['p1'].rows -eq 1)
Reset-Fake
$null = Invoke-ParkedHumansPollAndSync -Candidates @() -HeadsByProject @{} -SyncState $syncState -BaseUrl $base -Put $fakePut
Check 'failed clear: retried next tick, then dropped' ($script:calls.Count -eq 1 -and -not $syncState.ContainsKey('p1'))
# A configured project with zero candidates gets its empty set every tick (heartbeat) and stays.
Reset-Fake
$syncState = @{}
$null = Invoke-ParkedHumansPollAndSync -Candidates @() -HeadsByProject @{} -ConfiguredProjects @('p9') -SyncState $syncState -BaseUrl $base -Put $fakePut
Check 'configured, no candidate: empty PUT and the entry is kept' ($script:calls.Count -eq 1 -and $script:calls[0].url -like '*/p9/parked' -and $syncState.ContainsKey('p9'))

# --- wiring -------------------------------------------------------------------------------------
$wrapper = Get-Content -LiteralPath $sweepScript -Raw
Check 'wrapper dot-sources the lib' ($wrapper -match "\. \(Join-Path \`$PSScriptRoot 'lib/BoardParkedSync\.ps1'\)")
$expectedPathLine = '$boardParkedSyncPath = Join-Path $dataDir "state' + [char]92 + 'board-parked-sync.json"'
Check 'state file path is state + backslash + board-parked-sync.json' ($wrapper.Contains($expectedPathLine))
Check 'wrapper carries no stray control character' (-not ($wrapper -match '[\x00-\x08\x0B\x0C\x0E-\x1F]'))
Check 'the poll loop calls the sync with the same probe result' (
    ([regex]::Matches($wrapper, 'Invoke-ParkedIndexSync -State \$SyncState -Project \$proj -Probe \$pr ')).Count -eq 2 -and
    $wrapper -match '(?s)\$pr = & \$Probe \$proj.{0,600}Invoke-ParkedIndexSync -State \$SyncState -Project \$proj -Probe \$pr ')
Check 'the sweep runs the poll-and-sync once, with the configured projects' (
    ([regex]::Matches($wrapper, 'Invoke-ParkedHumansPollAndSync -Candidates \$candidates')).Count -eq 1 -and
    $wrapper -match '(?s)\$boardConfiguredProjects = .{0,300}Get-SweepDeclaredProjects.{0,300}sweepIntakeConfig\.clones\.Keys')
Check 'wrapper saves the sync state' ($wrapper -match 'Save-JsonState -Path \$boardParkedSyncPath -State \$boardParkedSyncState')
Check 'digest receives the ⚠ lines' ($wrapper -match 'Get-BoardParkedSyncDigestLines -State \$boardParkedSyncState')
Check 'a missing probe script is an error row, not a bare empty result' ($wrapper -match "reason = 'probe script not found'")

if ($script:failures -gt 0) { Write-Host "$script:failures failure(s)"; exit 1 }
Write-Host "all passed"
