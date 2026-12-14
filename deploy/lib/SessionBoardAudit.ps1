# deploy/lib/SessionBoardAudit.ps1 — the hourly session-board audit
# (T-session-board-rows-leak-without-host-crash design v2 D-3, Bohr msg-11948, go Einstein msg-11949).
#
# `mindwire session-board-audit` (src/spirrow_mindwire/session_board_audit.py) lists the loop rows
# that are still open past any run's budget and prints one `MINDWIRE_SESSION_BOARD_AUDIT {json}`
# line. This file decides WHEN it runs and turns its row into operator notices. It closes nothing.
#
# * At most once per -Interval (1h), gated by <data_dir>/state/session-board-audit.json
#   `last_run_at`. The stamp is written BEFORE the run, so a run that fails or times out still
#   counts: a broken audit costs one attempt an hour, never one per tick.
# * Notices go through the sweep's Send-NotificationIfChanged, with no state of their own (v2
#   Obj-1-3 cut). Key = `__session_board_open__/<uuid>` (or `__session_board_audit_unreadable__/
#   <project>`), signature = the UTC date alone (`yyyy-MM-dd`). So a row that stays open gets one
#   notice ATTEMPT per UTC day: Send-NotificationIfChanged records the signature even when the send
#   fails, so a failed send is not retried the same day, and is tried again the next day (go
#   msg-11949: the guarantee is one attempt a day, not one delivery a day). The row's class is in
#   the message, not the signature (PR #691 gate round 2 Obj-2-2): a row that turns local_alive ->
#   local_dead within the day does not earn a second attempt that day; the next day's notice
#   carries the new class. Pinned by tests/Test-SessionBoardAudit.ps1 ('same-day class change:
#   no second attempt').
# * Fail-open on the sweep: every failure is one log line, never a throw.
#
# Notice reader and fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): nothing here posts to a
# chatroom thread. The reader is the operator; the surface is the sweep's Discord notification.
#
# Repo convention: the wrapper passes the bounded probe and the sender as scriptblocks, so the test
# runs this without uv or Discord. Write-Log / Get-JsonState / Save-JsonState are the wrapper's.

$SessionBoardAuditPrefix = 'MINDWIRE_SESSION_BOARD_AUDIT '

function Test-SessionBoardAuditDue {
    param([hashtable]$State, [datetime]$NowUtc, [TimeSpan]$Interval = [TimeSpan]::FromHours(1))
    if ($null -eq $State -or -not $State.ContainsKey('last_run_at') -or -not $State['last_run_at']) { return $true }
    $raw = $State['last_run_at']
    try {
        if ($raw -is [datetime]) { $last = $raw.ToUniversalTime() }
        else {
            $last = [datetime]::Parse("$raw", [System.Globalization.CultureInfo]::InvariantCulture,
                [System.Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
        }
    }
    catch { return $true }
    # A stamp in the future (a clock that went back) must not silence the audit.
    if ($last -gt $NowUtc) { return $true }
    return (($NowUtc - $last) -ge $Interval)
}

function Get-SessionBoardAuditNotices {
    param($Row, [datetime]$NowUtc)
    $notices = @()
    if ($null -eq $Row) { return ,$notices }
    $day = $NowUtc.ToUniversalTime().ToString('yyyy-MM-dd')
    foreach ($r in @($Row.rows)) {
        if ($null -eq $r) { continue }
        $uuid = "$($r.uuid)"
        if (-not $uuid) { continue }
        $class = "$($r.class)"
        if (-not $class) { $class = 'unknown' }
        $where = "$($r.project)/$($r.thread) ($($r.identity))"
        if ($class -eq 'local_alive') {
            $hint = 'この host の記録では、行を宣言した conductor がまだ生きています。長すぎる run でないか確かめてください。'
        }
        elseif ($class -eq 'local_dead') {
            $hint = "この host の記録では conductor はもう居ません。プロセスツリー全体が無いことを確かめてから ``mindwire session-board-recover --uuid $uuid --confirm-no-process`` で閉じてください。"
        }
        else {
            $hint = 'この host はこの行の記録を持っていません。Conclair の session board で行を確認してください。'
        }
        $message = "⚠ session board に閉じられていない loop の行があります: $where`nuuid=$uuid class=$class started_at=$($r.started_at)`n" +
            "この行が残る間、同じスレッド・同じ identity の次の起動は重複で止まります。$hint"
        $notices += @{ key = "__session_board_open__/$uuid"; signature = $day; message = $message }
    }
    foreach ($u in @($Row.unreadable)) {
        if ($null -eq $u) { continue }
        $project = "$($u.project)"
        if (-not $project) { continue }
        $message = "⚠ session board の監査で $project の一覧を読めませんでした（$($u.detail)）。このプロジェクトの開いたままの行は確認できていません。"
        $notices += @{ key = "__session_board_audit_unreadable__/$project"; signature = $day; message = $message }
    }
    return ,$notices
}

function Get-SessionBoardAuditRow {
    param([string]$Stdout)
    $row = $null
    foreach ($line in @("$Stdout" -split "`r?`n")) {
        if (-not $line.StartsWith($SessionBoardAuditPrefix)) { continue }
        try { $row = $line.Substring($SessionBoardAuditPrefix.Length) | ConvertFrom-Json -ErrorAction Stop }
        catch { $row = $null }
    }
    return $row
}

function Invoke-SessionBoardAuditHourly {
    param(
        [Parameter(Mandatory)][string]$StatePath,
        [Parameter(Mandatory)][datetime]$NowUtc,
        # param($timeoutSeconds) -> the bounded probe's result hashtable (ok / code / stdout / error).
        [Parameter(Mandatory)][scriptblock]$Invoke,
        # param($key, $signature, $message) -> Send-NotificationIfChanged in the wrapper.
        [Parameter(Mandatory)][scriptblock]$Send,
        [int]$TimeoutSeconds = 120,
        [TimeSpan]$Interval = [TimeSpan]::FromHours(1)
    )
    try {
        $state = Get-JsonState -Path $StatePath
        if ($null -eq $state) { $state = @{} }
        if (-not (Test-SessionBoardAuditDue -State $state -NowUtc $NowUtc -Interval $Interval)) { return $null }
        $state['last_run_at'] = $NowUtc.ToString('o')
        Save-JsonState -Path $StatePath -State $state
        $r = & $Invoke $TimeoutSeconds
        if (-not $r.ok) {
            Write-Log "WARN session-board-audit: did not run ($($r.error)) — the sweep goes on, next try in 1h"
            return $null
        }
        $row = Get-SessionBoardAuditRow -Stdout "$($r.stdout)"
        if ($null -eq $row) {
            Write-Log "WARN session-board-audit: exit=$($r.code), no row — the sweep goes on"
            return $null
        }
        $notices = Get-SessionBoardAuditNotices -Row $row -NowUtc $NowUtc
        foreach ($n in @($notices)) { $null = & $Send $n.key $n.signature $n.message }
        Write-Log "session-board-audit: open_rows=$(@($row.rows).Count) unreadable=$(@($row.unreadable).Count)"
        return ,$notices
    }
    catch {
        Write-Log "WARN session-board-audit: $($_.Exception.Message) — the sweep goes on"
        return $null
    }
}
