# deploy/lib/SessionBoardHolder.ps1 — duplicate holders the conductor could not start past
# (T-session-board-row-orphaned-by-host-crash-blocks-thread-forever, design v1 D-4, kept by v2/v3).
#
# Pure functions only. A conductor whose session-board claim answered `duplicate` prints one
# `MINDWIRE_SESSION_BOARD_HOLDER {json}` line per holder that is not a live run on this host
# (src/spirrow_mindwire/loop_runner.py print_holder_notice). This turns those lines into operator
# notices; the sweep sends them through Send-NotificationIfChanged, so each holder is told once
# (key = holder uuid, signature = its class) and not again on every backoff.
#
# Notice reader and fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): nothing here posts to a
# chatroom thread (design v2 §2-2: a legitimate duplicate must not spam the thread). The reader is
# the operator; the surface is the sweep's Discord notification. Pinned by
# tests/Test-SessionBoardHolder.ps1.

$SessionBoardHolderPrefix = 'MINDWIRE_SESSION_BOARD_HOLDER '

function Get-SessionBoardHolderNotices {
    param([string[]]$Output)
    $notices = @()
    $seen = @{}
    foreach ($line in @($Output)) {
        $text = "$line"
        if (-not $text.StartsWith($SessionBoardHolderPrefix)) { continue }
        try { $row = $text.Substring($SessionBoardHolderPrefix.Length) | ConvertFrom-Json -ErrorAction Stop }
        catch { continue }
        $holder = "$($row.holder)"
        $class = "$($row.class)"
        if (-not $holder -or -not $class -or $seen.ContainsKey($holder)) { continue }
        $seen[$holder] = $true
        $where = "$($row.project)/$($row.thread) ($($row.identity))"
        if ($class -eq 'local_dead') {
            $hint = "この host の記録では holder の conductor (host=$($row.hostname)) はもう居ません。" +
                "ターンのプロセスツリー全体が無いことを確かめてから、slot を持つなら ``mindwire slot-recover ... --confirm-no-process``" +
                "（turn=$($row.turn_id)）、持たないなら ``mindwire session-board-recover --uuid $holder --confirm-no-process`` で閉じてください。"
        }
        else {
            $hint = "この host はこの holder の記録を持っていません（他 host の行、記録導入前の行、または isolation の無い host の行）。" +
                "Conclair の session board で行を確認してください。"
        }
        $message = "⚠ session board の重複で起動できません: $where`nholder=$holder class=$class`n$hint"
        $notices += @{ key = "__session_board_holder__/$holder"; signature = $class; message = $message }
    }
    return ,$notices
}

# T-session-board-rows-leak-without-host-crash D-2: a claimed row the run could not end. The
# conductor prints one `MINDWIRE_SESSION_BOARD_ROW_OPEN {json}` line per such row (loop_runner.py
# print_row_open_notice), on every exit path including a raised run. The sweep reads these lines
# BEFORE it looks at the exit code, so a run that exits non-zero still notifies (pinned by
# tests/Test-SessionBoardHolder.ps1, 'row-open notice survives a non-zero exit' and the source-order
# check). Key = row uuid, signature = cause: one notice per row and cause. Same reader and surface
# as the holder notice above (operator, Discord; never a chatroom post).

$SessionBoardRowOpenPrefix = 'MINDWIRE_SESSION_BOARD_ROW_OPEN '

function Get-SessionBoardRowOpenNotices {
    param([string[]]$Output)
    $notices = @()
    $seen = @{}
    foreach ($line in @($Output)) {
        $text = "$line"
        if (-not $text.StartsWith($SessionBoardRowOpenPrefix)) { continue }
        try { $row = $text.Substring($SessionBoardRowOpenPrefix.Length) | ConvertFrom-Json -ErrorAction Stop }
        catch { continue }
        $uuid = "$($row.uuid)"
        $cause = "$($row.cause)"
        if (-not $uuid -or -not $cause -or $seen.ContainsKey($uuid)) { continue }
        $seen[$uuid] = $true
        $where = "$($row.project)/$($row.thread) ($($row.identity))"
        $message = "⚠ session board の行を閉じられないまま run が終わりました: $where`nuuid=$uuid cause=$cause exit_confirmed=$($row.exit_confirmed)`n" +
            "この行が残る間、同じスレッド・同じ identity の次の起動は重複で止まります。プロセスが残っていないことを確かめてから閉じてください。"
        $notices += @{ key = "__session_board_row_open__/$uuid"; signature = $cause; message = $message }
    }
    return ,$notices
}

# Both notice kinds above, sent from one run's captured output (PR #691 gate round 2 Obj-2-1).
# The readers return their list with `return ,$notices` (one pipeline object); the caller must take
# it by assignment and iterate the variable. Wrapping the CALL in `@(...)` instead keeps that list as
# ONE nested element, so the loop ran once with array-valued .key/.signature/.message — two notices
# collapsed into one malformed send, and zero notices still made one empty send. The sweep calls
# this function, so the iteration shape it runs is the one tests/Test-SessionBoardHolder.ps1 pins
# ('run notices: zero lines, zero sends' and 'run notices: two rows, two independent sends').
# -Send is param([string]$Key, [string]$Signature, [string]$Message) (Send-NotificationIfChanged
# in the sweep). Returns the number of sends.
function Send-SessionBoardRunNotices {
    param([string[]]$Output, [Parameter(Mandatory)][scriptblock]$Send)
    $holderNotices = Get-SessionBoardHolderNotices -Output $Output
    $rowOpenNotices = Get-SessionBoardRowOpenNotices -Output $Output
    $sends = 0
    foreach ($n in $holderNotices) { $null = & $Send $n.key $n.signature $n.message; $sends++ }
    foreach ($n in $rowOpenNotices) { $null = & $Send $n.key $n.signature $n.message; $sends++ }
    return $sends
}
