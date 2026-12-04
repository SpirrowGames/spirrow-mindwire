# wip_gc: the daily clean-up of WIP leftovers in the impl clones (T-unified-stop-watchdog, design
# msg-10652). The logic and the criteria are in src/spirrow_mindwire/wip_gc.py; this file only
# decides WHEN it runs and what the sweep does with its one-line summary.
#
# * At most once per -Interval (24h), gated by <data_dir>/state/wip-gc.json `last_run_at`. The
#   stamp is written BEFORE the run, so a run that times out or throws still counts: a broken GC
#   costs one attempt a day, never one per tick.
# * The sweep calls it after the candidate loop, so it never counts against the pre-loop launch
#   budget.
# * Fail-open on the sweep: every failure is one log line, never a throw.
# * The summary's `notice` (set only when something was deleted in mode `on`, or an origin ref is a
#   candidate) is sent once through -Send. Being once per run, it is at most once per day.
#
# Repo convention: the wrapper passes the bounded probe and the sender as scriptblocks, so
# tests/Test-WipGc.ps1 runs this without uv or Discord.

function ConvertTo-WipGcUtc {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    return [datetime]::Parse("$Value", [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
}

# True when no run is recorded, the record is unreadable, it lies in the future (a clock that went
# back must not silence the GC), or -Interval has passed since it.
function Test-WipGcDue {
    param([hashtable]$State, [datetime]$NowUtc, [TimeSpan]$Interval = [TimeSpan]::FromHours(24))
    if ($null -eq $State -or -not $State.ContainsKey('last_run_at') -or -not $State['last_run_at']) { return $true }
    try { $last = ConvertTo-WipGcUtc $State['last_run_at'] }
    catch { return $true }
    if ($null -eq $last -or $last -gt $NowUtc) { return $true }
    return (($NowUtc - $last) -ge $Interval)
}

function Invoke-WipGcDaily {
    param(
        [Parameter(Mandatory)][string]$StatePath,
        [Parameter(Mandatory)][datetime]$NowUtc,
        # param($timeoutSeconds) -> the bounded probe's result hashtable (ok / code / stdout / error).
        [Parameter(Mandatory)][scriptblock]$Invoke,
        # param($message) -> sends one Discord message.
        [Parameter(Mandatory)][scriptblock]$Send,
        [int]$TimeoutSeconds = 60,
        [TimeSpan]$Interval = [TimeSpan]::FromHours(24)
    )
    try {
        $state = Get-JsonState -Path $StatePath
        if ($null -eq $state) { $state = @{} }
        if (-not (Test-WipGcDue -State $state -NowUtc $NowUtc -Interval $Interval)) { return $null }
        $state['last_run_at'] = $NowUtc.ToString('o')
        Save-JsonState -Path $StatePath -State $state
        $r = & $Invoke $TimeoutSeconds
        if (-not $r.ok) {
            Write-Log "WARN wip-gc: did not run ($($r.error)) — the sweep goes on, next try in 24h"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "WARN wip-gc: exit=$($r.code), no JSON on stdout — the sweep goes on"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        if ($obj.error) {
            Write-Log "WARN wip-gc: exit=$($r.code): $($obj.error)"
            return $obj
        }
        Write-Log ("wip-gc: mode=$($obj.mode) items=$($obj.items) deleted=$($obj.deleted) " +
                   "would_delete=$($obj.would_delete) remote_candidates=$($obj.remote_candidates) " +
                   "kept=$($obj.kept) errors=$($obj.errors) budget_exhausted=$($obj.budget_exhausted) " +
                   "seconds=$($obj.seconds)")
        if ($obj.cache_error) { Write-Log "wip-gc: criterion B off this run — $($obj.cache_error)" }
        if ($obj.notice) { $null = & $Send ([string]$obj.notice) }
        return $obj
    }
    catch {
        Write-Log "WARN wip-gc: $($_.Exception.Message) — the sweep goes on"
        return $null
    }
}
