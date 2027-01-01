# ownership-push: the sweep's periodic full PR-ownership pass (T-conductor-pushes-ownership-evidence
# B4; Einstein's go for B4 in this thread). The scan, the snapshot / single PUTs and their refusal
# handling live in src/spirrow_mindwire/ownership_push.py (`mindwire ownership-push`); this file only
# decides WHEN the pass runs and logs its one-line JSON summary.
#
# * At most one attempt per -Interval, gated by
#   <data_dir>/state/ownership-push.json `last_attempt_started_at`. The stamp is the START of the
#   attempt and is written BEFORE the run, so a run that fails, times out or throws still counts:
#   the next attempt is timed from the failed attempt's start (tests/Test-OwnershipPush.ps1,
#   'a failed attempt still stamps its start' and 'the next attempt is timed from the failed start').
# * With MINDWIRE_DECISION_DASHBOARD_URL unset or blank the step does nothing: no stamp, no run
#   (tests/Test-OwnershipPush.ps1, 'no dashboard URL: nothing runs, nothing is stamped').
# * One writer (B7, Bohr msg-15198 / msg-15200): the step is off unless this loop's sweep.json sets
#   `"ownership_push": {"enabled": true}` (Test-OwnershipPushEnabled). A missing key, an explicit
#   false, a non-bool value, a missing file or a file that does not parse all read as OFF, with a
#   WARN for the last two kinds: a typo must not start a second writer (tests/Test-OwnershipPush.ps1,
#   'Test-OwnershipPushEnabled ...' and 'disabled: nothing runs, nothing is stamped'). Only main's
#   sweep.json turns it on; that exactly one of the four production files does is checked at deploy.
# * Fail-open on the sweep: every failure is one log line, never a throw
#   (tests/Test-OwnershipPush.ps1, 'a throwing probe does not throw out of the step').
# * How much freshness margin the interval leaves is not claimed here; it is decided from the
#   pre-deployment measurements M1-M4 posted in the thread.
#
# Repo convention: the wrapper passes the bounded probe as a scriptblock, so
# tests/Test-OwnershipPush.ps1 runs this without uv or magickit.

function ConvertTo-OwnershipPushUtc {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    return [datetime]::Parse("$Value", [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
}

# True when no attempt is recorded, the record is unreadable, it lies in the future (a clock that
# went back must not silence the pass), or -Interval has passed since the last attempt STARTED.
function Test-OwnershipPushDue {
    param([hashtable]$State, [datetime]$NowUtc, [Parameter(Mandatory)][TimeSpan]$Interval)
    if ($null -eq $State -or -not $State.ContainsKey('last_attempt_started_at') -or
        -not $State['last_attempt_started_at']) { return $true }
    try { $last = ConvertTo-OwnershipPushUtc $State['last_attempt_started_at'] }
    catch { return $true }
    if ($null -eq $last -or $last -gt $NowUtc) { return $true }
    return (($NowUtc - $last) -ge $Interval)
}

function Test-OwnershipPushEnabled {
    param([Parameter(Mandatory)][string]$SweepConfigPath)
    if (-not (Test-Path -LiteralPath $SweepConfigPath)) { return $false }
    try {
        $cfg = Get-Content -LiteralPath $SweepConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    catch {
        Write-Log "WARN ownership-push: sweep.json does not parse — the push stays off"
        return $false
    }
    if ($null -eq $cfg -or -not ($cfg.PSObject.Properties.Name -contains 'ownership_push')) { return $false }
    $section = $cfg.ownership_push
    if ($section -isnot [System.Management.Automation.PSCustomObject]) {
        Write-Log "WARN ownership-push: sweep.json ownership_push is not an object — the push stays off"
        return $false
    }
    if (-not ($section.PSObject.Properties.Name -contains 'enabled')) { return $false }
    return ($section.enabled -is [bool] -and $section.enabled)
}

function Invoke-OwnershipPushTick {
    param(
        [Parameter(Mandatory)][string]$StatePath,
        [Parameter(Mandatory)][datetime]$NowUtc,
        # The dashboard base URL as the environment carries it; blank means the step is off.
        [AllowEmptyString()][string]$DashboardUrl,
        # Test-OwnershipPushEnabled's answer for this loop's sweep.json; false means the step is off.
        [Parameter(Mandatory)][bool]$Enabled,
        # param($timeoutSeconds) -> the bounded probe's result hashtable (ok / code / stdout / error).
        [Parameter(Mandatory)][scriptblock]$Invoke,
        [int]$TimeoutSeconds = 300,
        # No default: the one production value is $OwnershipPushInterval in run-conductor-scheduled.ps1.
        [Parameter(Mandatory)][TimeSpan]$Interval
    )
    try {
        if (-not $Enabled) { return $null }
        if (-not "$DashboardUrl".Trim()) { return $null }
        $state = Get-JsonState -Path $StatePath
        if ($null -eq $state) { $state = @{} }
        if (-not (Test-OwnershipPushDue -State $state -NowUtc $NowUtc -Interval $Interval)) { return $null }
        $state['last_attempt_started_at'] = $NowUtc.ToString('o')
        Save-JsonState -Path $StatePath -State $state
        $r = & $Invoke $TimeoutSeconds
        if (-not $r.ok) {
            Write-Log "WARN ownership-push: probe failed or timed out ($($r.error)) — it may have scanned or sent before stopping; the sweep goes on, next try after the interval"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "WARN ownership-push: exit=$($r.code), no JSON on stdout — the sweep goes on"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        $send = $obj.send
        Write-Log ("ownership-push: complete=$($obj.complete) records=$($obj.records) " +
                   "mode=$($send.mode) snapshot_status=$($send.snapshot_status) sent=$($send.sent) " +
                   "stopped_after_failure=$($send.stopped_after_failure)")
        return $obj
    }
    catch {
        Write-Log "WARN ownership-push: $($_.Exception.Message) — the sweep goes on"
        return $null
    }
}
