# Stall ledger digest (T-stalled-pr-has-no-detector D-16d-2; Bohr msg-10257 §2 as amended by
# msg-10259 Obj-8-2 / Obj-8-3 and msg-10261, accepted at msg-10262).
#
# One extra Discord message a day, sent right after the daily digest landed, through the same
# Send-Notification and under the same $DigestBudget. It is its own message so it never competes
# with the digest body for characters (Obj-8-3).
#
# Reader and fallback surface: the reader is the digest's human reader on the existing webhook (no
# chatroom thread is posted to). A message that does not land is not acked, so the same records come
# back at the next digest (Obj-8-2): a failure repeats a notice, it never drops one.
#
# Two steps:
#   1. `stall_ledger_tick.py --digest-render --budget N`: reads the ledger store, the notice state and
#      the newest heartbeat; writes nothing. Returns the text and the records it shows (`posted`).
#   2. ONLY if the post landed (status 'sent'), `--digest-ack <file>` with exactly that `posted` list.
#      Skipped, failed, or a degraded/failure message: no ack.
# A render that fails, or returns no JSON, is still one visible message (never a silently absent
# notice); a render that says `degraded` (its fixed part alone exceeds the budget) sends
# New-DegradedDigestMessage and acks nothing.
#
# Calls Write-Log, Get-ProbeJsonLine, New-ProbeInputFile, Remove-ProbeInputFile and
# New-DegradedDigestMessage at call time (all defined in run-conductor-scheduled.ps1). Never throws.

function Send-StallLedgerDigest {
    param(
        [Parameter(Mandatory)][string]$ScriptPath,
        [Parameter(Mandatory)][string]$DataDir,
        [Parameter(Mandatory)][int]$Budget,
        [Parameter(Mandatory)][string]$CurrentPeriod,
        # { param($arguments, $timeoutSeconds, $label) } -> Invoke-BoundedUvProbe result
        [Parameter(Mandatory)][scriptblock]$Invoke,
        # { param($message) } -> Send-Notification result
        [Parameter(Mandatory)][scriptblock]$Send,
        [int]$TimeoutSeconds = 120
    )
    $outcome = @{ sent = $null; acked = $false; posted = 0; reason = $null }
    try {
        $render = & $Invoke @($ScriptPath, '--data-dir', $DataDir, '--digest-render', '--budget', "$Budget") $TimeoutSeconds 'stall-digest-render'
        $json = $null
        if ($render.ok -and $render.code -eq 0) { $json = Get-ProbeJsonLine -Result $render }
        $parsed = $null
        if ($json) { try { $parsed = $json | ConvertFrom-Json } catch { $parsed = $null } }
        if ($null -eq $parsed -or $parsed.kind -ne 'stall_digest') {
            $why = if (-not $render.ok) { "$($render.error)" } elseif ($render.code -ne 0) { "exit=$($render.code)" } else { 'no JSON' }
            Write-Log "stall digest: render failed ($why) — sending the failure line, nothing acked"
            $outcome.reason = 'render-failed'
            $outcome.sent = & $Send "MindWire stall ledger — 描画に失敗しました ($why)。--report で確認してください。"
            return $outcome
        }
        if ($parsed.degraded) {
            Write-Log "stall digest: fixed part exceeds the budget ($Budget) — degraded message, nothing acked"
            $outcome.reason = 'degraded'
            $outcome.sent = & $Send (New-DegradedDigestMessage -WaitingCount ([int]$parsed.open_total) -CurrentPeriod $CurrentPeriod)
            return $outcome
        }
        $posted = @($parsed.posted)
        $outcome.posted = $posted.Count
        $outcome.sent = & $Send ([string]$parsed.text)
        $status = if ($outcome.sent -is [hashtable]) { $outcome.sent['status'] } else { "$($outcome.sent)" }
        if ($status -ne 'sent') {
            Write-Log "stall digest: not delivered (status=$status) — nothing acked; the same records come back next digest"
            $outcome.reason = 'not-delivered'
            return $outcome
        }
        if ($posted.Count -eq 0) { $outcome.reason = 'nothing-to-ack'; return $outcome }
        $inputFile = $null
        try {
            $inputFile = New-ProbeInputFile -Json (@{ posted = $posted } | ConvertTo-Json -Depth 6 -Compress) -Label 'stall-digest-ack'
            $ackResult = & $Invoke @($ScriptPath, '--data-dir', $DataDir, '--digest-ack', $inputFile) $TimeoutSeconds 'stall-digest-ack'
        }
        finally { Remove-ProbeInputFile -Path $inputFile }
        if ($ackResult.ok -and $ackResult.code -eq 0) {
            $outcome.acked = $true
            Write-Log "stall digest: delivered, acked $($posted.Count): $(Get-ProbeJsonLine -Result $ackResult)"
        }
        else {
            $outcome.reason = 'ack-failed'
            $detail = if ($ackResult.ok) { "exit=$($ackResult.code) $(Get-ProbeJsonLine -Result $ackResult)" } else { "$($ackResult.error)" }
            Write-Log "stall digest: delivered but ack failed ($detail) — those records are shown again next digest"
        }
        return $outcome
    }
    catch {
        Write-Log "stall digest failed ($($_.Exception.Message)) — nothing acked; sweep continues"
        $outcome.reason = 'error'
        return $outcome
    }
}
