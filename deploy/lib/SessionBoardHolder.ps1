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
