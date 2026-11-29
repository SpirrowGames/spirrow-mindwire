# Board parked index sync (T-human-parked-threads-do-not-reach-the-todo-board, Bohr msg-10170 r2,
# endorsed by Einstein in the reply that followed it).
#
# WHY. The board's decision cards exist only for threads whose decision material the conductor pushed,
# and material is pushed only when the conductor itself ran the thread and parked it on a decision.
# On 2026-11-29 46 threads waited on a human and the board showed about one card. The 21 HUMAN-TASK
# parks push no material by design (D4', msg-5932), and the 23 threads whose last post came from
# someone other than the conductor are only head-skipped, so they never reach Send-HumanParkAlert.
# Nobody saw anything wrong: the human read "nothing is waiting for me", the loop read "waiting on
# the human".
#
# WHAT. Once per tick, per project, the wrapper PUTs the parked rows that scripts/parked_humans.py
# already computed (the same rows the digest shows) to magickit's
# `PUT /v1/decisions/{project}/parked`, replacing that project's set. The board only displays what it
# receives; it never reads `NEXT:` itself (D-2: the grammar has one reader, msg-1391 §13.2).
#
# CONTRACT (msg-10170 r2):
#   * body = { schema: 1, generated_at, stale_after_seconds, scope: "sweep-candidates", rows: [...] }
#   * each row carries exactly five keys: thread_id, head_msg_id, lane, last_msg_at (or null),
#     protocol_violation. No free text: operator_task, the message body and the ASK text are never
#     sent (D2', msg-5934). W6 pins the key set.
#   * PUT every tick, including `rows: []` — no signature suppression (Obj-1-1 cut). The PUT is the
#     board's heartbeat: magickit records received_at and shows a stale band once
#     now - received_at > stale_after_seconds (Obj-1-3).
#   * PUT only on a complete read (Obj-1-2): the probe ran and errors[] carries no row except
#     `timestamp unreadable: ...`, whose row stays in parked with last_msg_at null, so the set is
#     still whole. An incomplete read is NOT PUT — replacing with a partial set would erase rows that
#     are really parked. The board keeps the previous set and goes stale on its own.
#   * fail-open (ADR-2026-09-18-22 D-4): a failed PUT or an incomplete read writes one log line and
#     increments the project's consecutive-failure count; nothing else in the tick changes. A 2xx
#     resets the count to 0. The daily digest shows `⚠ board 同期失敗: <project> N tick` while the
#     count is non-zero.
#
# Who reads what this produces, and the surface when the reader is unreachable
# (OBL-CHATROOM-PRODUCER-READER-SURFACE): this lib posts nothing into a chatroom thread. Its payload
# goes to the magickit board, read by the human; when magickit cannot be reached, the reader is
# reached through surface (1): the wrapper log line plus the ⚠ line of the daily digest (Discord),
# and the board's own stale band once the last heartbeat ages out.
#
# Calls Write-Log and Invoke-MaterialPut (the wrapper's HTTP PUT seam, same host and the same
# -SkipHttpErrorCheck / no-proxy handling as the material PUT) at call time; tests define both.

# The longest a regular tick runs between two PUTs: the 1-minute scheduled trigger (docs/deploy.md,
# IgnoreNew) plus one bounded conductor run (DEFAULT_CONDUCTOR_RUN_HARD_BUDGET_S = 4840 s), rounded
# up. The probe runs after the candidate loop, so a tick that launched a turn PUTs only once that
# turn ends; using the 1-minute trigger alone would paint the board stale during every turn.
$BoardParkedTickIntervalSeconds = 5400
# msg-10170 r2: stale_after_seconds = the wrapper's tick interval x 3.
$BoardParkedStaleAfterSeconds = 3 * $BoardParkedTickIntervalSeconds

# The five keys a row may carry (W6). The order is the wire order.
$BoardParkedRowKeys = @('thread_id', 'head_msg_id', 'lane', 'last_msg_at', 'protocol_violation')

# The PUT target. Same base URL and the same EscapeDataString call as New-MaterialUrl /
# New-DecisionLink (I-17): one host, one encoding.
function New-ParkedIndexUrl {
    param([string]$BaseUrl, [string]$Project)
    $encodedProject = [uri]::EscapeDataString($Project)
    return "$($BaseUrl.TrimEnd('/'))/v1/decisions/$encodedProject/parked"
}

# Whether this tick's probe result is a complete read of the project (Obj-1-2). Returns
# @{ complete = $bool; reason = $string|$null }. The only error row that keeps the read complete is
# `timestamp unreadable: ...` (parked_humans.py keeps that row in parked with last_msg_at null). Every
# other row — a per-thread fetch failure, or the wrapper's `__probe__` row for a whole-poll failure —
# makes it incomplete. A $null probe is incomplete too.
function Test-ParkedProbeComplete {
    param($Probe)
    if ($null -eq $Probe) { return @{ complete = $false; reason = 'no probe result' } }
    $bad = @()
    foreach ($e in @($Probe.errors)) {
        if ($null -eq $e) { continue }
        $why = "$($e.reason)"
        if ($why.StartsWith('timestamp unreadable')) { continue }
        $bad += "$($e.thread_id): $why"
    }
    if ($bad.Count -gt 0) {
        $first = $bad[0]
        if ($first.Length -gt 120) { $first = $first.Substring(0, 120) + '…' }
        $more = if ($bad.Count -gt 1) { " (+$($bad.Count - 1))" } else { '' }
        return @{ complete = $false; reason = "incomplete read: $first$more" }
    }
    return @{ complete = $true; reason = $null }
}

# The PUT body for one project. Rows are built key by key from $BoardParkedRowKeys, so a field added
# to the probe's rows later (operator_task, jev_line, ...) cannot ride along (W6, D2').
function New-ParkedIndexBody {
    param(
        $Probe,
        [string]$GeneratedAt,
        [int]$StaleAfterSeconds = $BoardParkedStaleAfterSeconds
    )
    $rows = @()
    foreach ($p in @($Probe.parked)) {
        if ($null -eq $p) { continue }
        $lma = $p.last_msg_at
        $rows += [ordered]@{
            thread_id          = "$($p.thread_id)"
            head_msg_id        = "$($p.head_msg_id)"
            lane               = if ($p.lane) { "$($p.lane)" } else { 'decision' }
            last_msg_at        = if ($null -eq $lma -or "$lma" -eq '') { $null } else { "$lma" }
            protocol_violation = [bool]$p.protocol_violation
        }
    }
    $body = [ordered]@{
        schema              = 1
        generated_at        = $GeneratedAt
        stale_after_seconds = $StaleAfterSeconds
        scope               = 'sweep-candidates'
        rows                = $rows
    }
    # -InputObject so an empty $rows stays `[]` instead of being unrolled away (W2).
    return (ConvertTo-Json -InputObject $body -Depth 5 -Compress)
}

# Read one field from a state entry that may be a hashtable (written this tick) or a PSCustomObject
# (re-read from disk by Get-JsonState).
function Get-BoardSyncField {
    param($Entry, [string]$Name)
    if ($null -eq $Entry) { return $null }
    if ($Entry -is [System.Collections.IDictionary]) {
        if ($Entry.Contains($Name)) { return $Entry[$Name] }
        return $null
    }
    if ($Entry.PSObject.Properties.Name -contains $Name) { return $Entry.$Name }
    return $null
}

# One project, one tick. Never throws. $State is the board-sync state map (project -> { failures;
# reason; last_attempt_at; last_success_at; rows }), updated in place. $Put defaults to the wrapper's
# Invoke-MaterialPut seam. Returns @{ outcome = 'pushed'|'incomplete'|'put_failed'; reason; put }.
function Invoke-ParkedIndexSync {
    param(
        [hashtable]$State,
        [string]$Project,
        $Probe,
        [string]$BaseUrl,
        [string]$NowIso,
        [scriptblock]$Put = { param($u, $b) Invoke-MaterialPut -Url $u -BodyJson $b }
    )
    $prev = if ($State.ContainsKey($Project)) { $State[$Project] } else { $null }
    $prevFailures = [int](Get-BoardSyncField -Entry $prev -Name 'failures')
    $lastSuccess = Get-BoardSyncField -Entry $prev -Name 'last_success_at'

    $check = Test-ParkedProbeComplete -Probe $Probe
    $outcome = $null; $reason = $null; $putResult = $null
    if (-not $check.complete) {
        $outcome = 'incomplete'
        $reason = $check.reason
    }
    else {
        $url = New-ParkedIndexUrl -BaseUrl $BaseUrl -Project $Project
        $body = New-ParkedIndexBody -Probe $Probe -GeneratedAt $NowIso
        try { $putResult = & $Put $url $body }
        catch { $putResult = @{ ok = $false; status = $null; error = "put threw: $($_.Exception.Message)" } }
        if ($null -ne $putResult -and $putResult.ok) { $outcome = 'pushed' }
        else {
            $outcome = 'put_failed'
            $reason = if ($null -eq $putResult) { 'put returned nothing' }
                      elseif ($putResult.status) { "put_http_$($putResult.status)" }
                      else { "put_error: $($putResult.error)" }
        }
    }

    $rowCount = @($Probe.parked | Where-Object { $null -ne $_ }).Count
    if ($outcome -eq 'pushed') {
        $State[$Project] = @{ failures = 0; reason = $null; last_attempt_at = $NowIso; last_success_at = $NowIso; rows = $rowCount }
        if ($prevFailures -gt 0) {
            Write-Log "board parked sync recovered [$Project]: $rowCount row(s) after $prevFailures failed tick(s)"
        }
        else { Write-Log "board parked sync [$Project]: $rowCount row(s)" }
    }
    else {
        $n = $prevFailures + 1
        # rows = what the board last ACCEPTED, unchanged by a failed tick: Limit-BoardSyncState keeps
        # an entry whose board still shows rows, so the clearing PUT is retried until it lands.
        $State[$Project] = @{ failures = $n; reason = $reason; last_attempt_at = $NowIso; last_success_at = $lastSuccess
                              rows = [int](Get-BoardSyncField -Entry $prev -Name 'rows') }
        if ($outcome -eq 'incomplete') {
            Write-Log "board parked sync skipped [$Project]: $reason — not PUT, board keeps its previous set (failed $n tick(s))"
        }
        else {
            Write-Log "board parked sync FAILED [$Project]: $reason — fail-open, board goes stale (failed $n tick(s))"
        }
    }
    return @{ outcome = $outcome; reason = $reason; put = $putResult }
}

# The projects this tick syncs (PR #617 gate round 1, objection 2): the union of
#   * the projects polled this tick (candidates and refused intake),
#   * the projects sweep.json configures (`projects` and `clones` keys) — polled or not, so a project
#     whose last candidate went away still gets its heartbeat and its complete empty set, and
#   * every project already in the sync state — so a project that was synced with rows and has since
#     left the configuration gets the empty replacement that clears its rows from the board.
# A project with no candidate is a complete read of zero rows (Invoke-ParkedHumansProbe returns an
# empty result with no error row), and the scope is sweep-candidates, so `rows: []` is its true set.
function Get-BoardParkedSyncProjects {
    param([string[]]$Polled = @(), [string[]]$Configured = @(), [hashtable]$State = @{})
    $all = @($Polled) + @($Configured) + @(if ($null -ne $State) { @($State.Keys | ForEach-Object { [string]$_ }) })
    return @($all | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Sort-Object -Unique)
}

# Drop state for a project that is neither polled nor configured, but only once the board holds
# nothing for it: its last accepted set was empty and no sync is failing. Until then the entry stays,
# so Get-BoardParkedSyncProjects keeps the project in the loop and the ⚠ line keeps showing.
function Limit-BoardSyncState {
    param([hashtable]$State, [string[]]$Keep)
    foreach ($k in @($State.Keys)) {
        if ($Keep -contains $k) { continue }
        $failures = [int](Get-BoardSyncField -Entry $State[$k] -Name 'failures')
        $rows = [int](Get-BoardSyncField -Entry $State[$k] -Name 'rows')
        if ($failures -le 0 -and $rows -le 0) { $State.Remove($k) }
    }
}

# The daily digest's ⚠ lines: one per project whose last sync did not succeed.
function Get-BoardParkedSyncDigestLines {
    param([hashtable]$State)
    $out = @()
    if ($null -eq $State) { return $out }
    foreach ($k in @($State.Keys | Sort-Object)) {
        $n = [int](Get-BoardSyncField -Entry $State[$k] -Name 'failures')
        if ($n -le 0) { continue }
        $why = "$(Get-BoardSyncField -Entry $State[$k] -Name 'reason')"
        $last = Get-BoardSyncField -Entry $State[$k] -Name 'last_success_at'
        $since = if ($last) { "最終同期 $last" } else { '未同期' }
        $out += "⚠ board 同期失敗: $k $n tick ($since; $why)"
    }
    return $out
}
