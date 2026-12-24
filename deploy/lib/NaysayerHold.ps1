# Naysayer backend hold episodes — T-transient-naysayer-502-should-not-quarantine, design v2.1
# (Bohr msg-11757 v1 / msg-11759 v2 / msg-11761 v2.1, go Einstein msg-11762).
#
# When mindwire-loop exits $NaysayerBackendHeldExitCode (16), the run was ended by the naysayer's
# Lexora backend answering 502 with a transient hold (quota_hold / failure_hold) before the held
# naysayer call posted anything (posts by other roles earlier in the same run are not covered). The sweep does not quarantine it: it reverts the LAUNCH, leaves retry-pending alone and
# waits, keeping ONE episode per thread in state\naysayer-hold.json (D-3a). This file holds the pure
# part of that: the state shape, the schedule, the cap, the end-of-episode rule and the notice. The
# sweep (deploy/run-conductor-scheduled.ps1) does the I/O. tests/Test-NaysayerHold.ps1 pins it.
#
# Episode record, one per candidate key:
#   @{ set_id; first_at; deadline; last_at; next_at; attempts; last_reason; role; hold_until; project;
#      thread_id }
# * set_id names the run of overlapping episodes the record belongs to; the host-wide notice's
#   signature (Get-NaysayerHoldSetId / Get-NaysayerHoldNotice).
# * first_at / deadline / attempts are kept when the reason changes (quota_hold -> failure_hold):
#   the episode belongs to the thread, not to the reason (Obj-1-2).
# * deadline = first_at + $NaysayerHoldMaxWait, persisted, and evaluated on EVERY tick the
#   candidate comes up, including while it is waiting (Obj-1-1); next_at never passes it.
# * The episode ends only on exit 0 / 2 of the same candidate, on quarantine (the cap, or any
#   other path), or on Clear-Quarantine (D-3b). Any other exit leaves it as it is, so alternating
#   a hold with another failure cannot reset the cap.

# D-4: give up after 6 h from the first hold, or 30 holds, whichever comes first.
$NaysayerHoldMaxWait = [TimeSpan]::FromHours(6)
$NaysayerHoldMaxAttempts = 30
# D-3: the wait between holds — 5, 10, then every 15 min (as exit 15). D-0 found that a hold
# answer starts no codex process (Lexora's codex_availability returns before _check_version), so
# the 30-min widening the design reserved for a quota-consuming hold is not applied.
$NaysayerHoldRetryBase = [TimeSpan]::FromMinutes(5)
$NaysayerHoldRetryCap = [TimeSpan]::FromMinutes(15)
# D-4: one notice, host-wide, once the oldest open episode is an hour old.
$NaysayerHoldNoticeAfter = [TimeSpan]::FromHours(1)
$NaysayerHoldNoticeKey = 'naysayer-hold'

function ConvertTo-NaysayerHoldIso {
    param($Value)
    if ($null -eq $Value -or "$Value" -eq '') { return '' }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime().ToString('o') }
    try {
        return ([datetime]::Parse("$Value", [Globalization.CultureInfo]::InvariantCulture,
                [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal)).ToString('o')
    } catch { return '' }
}

function ConvertFrom-NaysayerHoldIso {
    param([string]$Value)
    if (-not $Value) { return $null }
    try {
        return [datetime]::Parse($Value, [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal)
    } catch { return $null }
}

# The MINDWIRE_NAYSAYER_HELD_PAYLOAD row of an exit-16 run, as @{ role; lexora_reason; hold_until;
# detail }. An unreadable or missing row yields lexora_reason 'unknown': the exit code alone already
# says the naysayer backend was held.
function Get-NaysayerHeldPayload {
    param($Output)
    $out = @{ role = ''; lexora_reason = 'unknown'; hold_until = ''; detail = '' }
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_NAYSAYER_HELD_PAYLOAD\s+(.*)$') {
            try {
                $p = $Matches[1] | ConvertFrom-Json -ErrorAction Stop
                if ($p.role) { $out.role = "$($p.role)" }
                if ($p.lexora_reason -and "$($p.lexora_reason)" -match '^(quota_hold|failure_hold)$') {
                    $out.lexora_reason = "$($p.lexora_reason)"
                }
                if ($p.hold_until) { $out.hold_until = ConvertTo-NaysayerHoldIso $p.hold_until }
                if ($p.detail) { $out.detail = "$($p.detail)" }
            } catch { }
            break
        }
    }
    return $out
}

function ConvertTo-NaysayerHoldState {
    param($State)
    $out = @{}
    if ($null -eq $State) { return $out }
    $pairs = if ($State -is [hashtable]) { $State.GetEnumerator() | ForEach-Object { @{ k = $_.Key; v = $_.Value } } }
             else { $State.PSObject.Properties | ForEach-Object { @{ k = $_.Name; v = $_.Value } } }
    foreach ($pair in $pairs) {
        $v = $pair.v
        if ($null -eq $v) { continue }
        $get = { param($n) if ($v -is [hashtable]) { $v[$n] } else { $v.$n } }
        $first = ConvertTo-NaysayerHoldIso (& $get 'first_at')
        if (-not $first) { continue }
        $deadline = ConvertTo-NaysayerHoldIso (& $get 'deadline')
        if (-not $deadline) { $deadline = (ConvertFrom-NaysayerHoldIso $first).Add($NaysayerHoldMaxWait).ToString('o') }
        $out[$pair.k] = @{
            set_id      = ConvertTo-NaysayerHoldIso (& $get 'set_id')
            first_at    = $first
            deadline    = $deadline
            last_at     = ConvertTo-NaysayerHoldIso (& $get 'last_at')
            next_at     = ConvertTo-NaysayerHoldIso (& $get 'next_at')
            attempts    = [int](& $get 'attempts')
            last_reason = "$(& $get 'last_reason')"
            role        = "$(& $get 'role')"
            hold_until  = ConvertTo-NaysayerHoldIso (& $get 'hold_until')
            project     = "$(& $get 'project')"
            thread_id   = "$(& $get 'thread_id')"
        }
    }
    return $out
}

# Record one more hold of $Key. A new episode starts at $NowUtc with deadline first_at + MaxWait; an
# open one keeps first_at, deadline and the attempt count whatever the reason is now (Obj-1-2).
# next_at = min(max(now + backoff, hold_until), deadline) (Obj-1-1). Pure apart from mutating $State.
function Update-NaysayerHoldEpisode {
    param([hashtable]$State, [string]$Key, [string]$Project, [string]$ThreadId, [hashtable]$Payload,
          [datetime]$NowUtc, [string[]]$EndedKeys = @())
    $now = $NowUtc.ToUniversalTime()
    $prev = $State[$Key]
    $attempts = if ($null -ne $prev) { [int]$prev.attempts + 1 } else { 1 }
    $first = if ($null -ne $prev -and $prev.first_at) { ConvertFrom-NaysayerHoldIso "$($prev.first_at)" } else { $null }
    if ($null -eq $first) { $first = $now }
    $deadline = if ($null -ne $prev -and $prev.deadline) { ConvertFrom-NaysayerHoldIso "$($prev.deadline)" } else { $null }
    if ($null -eq $deadline) { $deadline = $first.Add($NaysayerHoldMaxWait) }
    $minutes = [Math]::Min($NaysayerHoldRetryCap.TotalMinutes,
        $NaysayerHoldRetryBase.TotalMinutes * [Math]::Pow(2, [Math]::Min($attempts - 1, 10)))
    $next = $now.AddMinutes($minutes)
    $holdUntil = ConvertFrom-NaysayerHoldIso "$($Payload.hold_until)"
    if ($null -ne $holdUntil -and $holdUntil -gt $next) { $next = $holdUntil }
    if ($next -gt $deadline) { $next = $deadline }
    # set_id names the run of overlapping episodes this one belongs to (PR-gate r1 #1): an open
    # episode keeps its own; a new one joins the set already open (inherits the earliest set_id
    # still held), or starts a new set at its own first_at when no episode is open.
    $setId = if ($null -ne $prev -and $prev.set_id) { "$($prev.set_id)" } else { Get-NaysayerHoldSetId -State $State -Exclude $Key -EndedKeys $EndedKeys }
    if (-not $setId) { $setId = $first.ToString('o') }
    $rec = @{
        set_id      = $setId
        first_at    = $first.ToString('o')
        deadline    = $deadline.ToString('o')
        last_at     = $now.ToString('o')
        next_at     = $next.ToString('o')
        attempts    = $attempts
        last_reason = "$($Payload.lexora_reason)"
        role        = "$($Payload.role)"
        hold_until  = if ($null -ne $holdUntil) { $holdUntil.ToString('o') } else { '' }
        project     = $Project
        thread_id   = $ThreadId
    }
    $State[$Key] = $rec
    return $rec
}

# What the sweep does with $Key this tick, from its episode alone (no Lexora call is needed):
#   'none' — no open episode; 'wait' — still before next_at; 'cap' — the deadline has passed or
#   the attempt cap is used up: quarantine now, without launching (D-4, Obj-1-1); 'retry' — launch.
function Get-NaysayerHoldDisposition {
    param([hashtable]$State, [string]$Key, [datetime]$NowUtc)
    if ($null -eq $State -or -not $State.ContainsKey($Key)) { return 'none' }
    $rec = $State[$Key]
    $now = $NowUtc.ToUniversalTime()
    if (Test-NaysayerHoldCapReached -Record $rec -NowUtc $now) { return 'cap' }
    $next = ConvertFrom-NaysayerHoldIso "$($rec.next_at)"
    if ($null -ne $next -and $now -lt $next) { return 'wait' }
    return 'retry'
}

# Whether the episode has used up its 6 h or its 30 holds. An unreadable deadline counts as passed
# (fail-closed: an episode whose limit cannot be read is not kept waiting).
function Test-NaysayerHoldCapReached {
    param($Record, [datetime]$NowUtc)
    if ($null -eq $Record) { return $false }
    if ([int]$Record.attempts -ge $NaysayerHoldMaxAttempts) { return $true }
    $deadline = ConvertFrom-NaysayerHoldIso "$($Record.deadline)"
    if ($null -eq $deadline) { return $true }
    return $NowUtc.ToUniversalTime() -ge $deadline
}

# D-3b: only exit 0 or exit 2 of the same candidate ends its episode (quarantine and Clear-Quarantine
# end it at their own sites). Every other exit, 16 included, leaves the episode as it is.
function Test-NaysayerHoldEpisodeOver {
    param([int]$ExitCode)
    return ($ExitCode -eq 0 -or $ExitCode -eq 2)
}

# The failure_class a cap quarantine records: lexora_<last reason> (D-4), the same label the
# stall-ledger's failure_class gives the MINDWIRE_LEXORA_FAILURE line (failure_class.py).
function Get-NaysayerHoldFailureClass {
    param($Record)
    $r = "$($Record.last_reason)"
    if ($r -match '^(quota_hold|failure_hold)$') { return "lexora_$r" }
    return 'unknown'
}

# The quarantine notice line of a cap quarantine: why, how long, how many holds, the last reason.
function Get-NaysayerHoldCapMessage {
    param([string]$Key, $Record, [datetime]$NowUtc)
    $why = if ([int]$Record.attempts -ge $NaysayerHoldMaxAttempts) { "$NaysayerHoldMaxAttempts 回の上限" }
           else { "最初の hold から $([int]$NaysayerHoldMaxWait.TotalHours) 時間の期限" }
    return "MindWire: **$Key** は naysayer の Lexora backend が hold を返し続けたため隔離しました " +
           "(lexora_reason=$($Record.last_reason), $why に達しました; hold $($Record.attempts) 回, " +
           "最初の hold $($Record.first_at))。復帰するには " +
           "``pwsh deploy/Clear-Quarantine.ps1 -Thread '$Key' -Reason '...'``。"
}

# The set_id an episode opening now joins: the earliest set_id among the open episodes other than
# $Exclude ('' when none is open). A record from before set_id existed counts with its first_at.
# $EndedKeys are episodes that have already ended this sweep but are not yet removed (a quarantine
# record exists: PR-gate r2 #1); they are not members, so a new episode never inherits their set_id.
# Pinned by tests/Test-NaysayerHold.ps1 'set: an ended (quarantined) episode is not inherited'.
function Get-NaysayerHoldSetId {
    param([hashtable]$State, [string]$Exclude = '', [string[]]$EndedKeys = @())
    if ($null -eq $State) { return '' }
    $ids = @()
    foreach ($k in @($State.Keys)) {
        if ($k -eq $Exclude -or @($EndedKeys) -contains $k) { continue }
        $id = if ($State[$k].set_id) { "$($State[$k].set_id)" } else { "$($State[$k].first_at)" }
        $t = ConvertFrom-NaysayerHoldIso $id
        if ($null -ne $t) { $ids += $t }
    }
    if ($ids.Count -eq 0) { return '' }
    return ($ids | Sort-Object | Select-Object -First 1).ToString('o')
}

# The host-wide one-hour notice (D-4): $null while no open episode is an hour old. Its signature is
# the set_id of the open episodes (Get-NaysayerHoldSetId), which stays the same while any member of
# the overlapping run is still open — the oldest member ending does not change it (PR-gate r1 #1,
# pinned by tests/Test-NaysayerHold.ps1 'notice: removing the oldest member keeps the signature').
# So it is sent once per run of overlapping episodes, and again only after they have all ended and a
# new one has lasted an hour.
function Get-NaysayerHoldNotice {
    param([hashtable]$State, [datetime]$NowUtc)
    if ($null -eq $State -or $State.Count -eq 0) { return $null }
    $now = $NowUtc.ToUniversalTime()
    $rows = @()
    foreach ($k in @($State.Keys | Sort-Object)) {
        $first = ConvertFrom-NaysayerHoldIso "$($State[$k].first_at)"
        if ($null -eq $first) { continue }
        $rows += [pscustomobject]@{ key = $k; first = $first; rec = $State[$k] }
    }
    if ($rows.Count -eq 0) { return $null }
    $earliest = ($rows | Sort-Object first | Select-Object -First 1).first
    if (($now - $earliest) -lt $NaysayerHoldNoticeAfter) { return $null }
    $lines = @("MindWire: naysayer の Lexora backend が hold を返しているため、次のスレッドを隔離せずに待っています" +
               "（最初の hold から $([int]$NaysayerHoldMaxWait.TotalHours) 時間か $NaysayerHoldMaxAttempts 回で隔離に回します）。")
    foreach ($r in ($rows | Sort-Object first)) {
        $lines += "- $($r.key): lexora_reason=$($r.rec.last_reason), hold $($r.rec.attempts) 回, 最初 $($r.rec.first_at), 期限 $($r.rec.deadline)"
    }
    $signature = Get-NaysayerHoldSetId -State $State
    if (-not $signature) { $signature = $earliest.ToString('o') }
    return @{ key = $NaysayerHoldNoticeKey; signature = $signature; message = ($lines -join "`n") }
}

# Drop episodes whose thread left the sweep (closed, unregistered). Returns the removed keys.
function Remove-NaysayerHoldNotCandidates {
    param([hashtable]$State, [string[]]$CandidateKeys)
    $removed = @()
    foreach ($k in @($State.Keys)) {
        if (@($CandidateKeys) -notcontains $k) { [void]$State.Remove($k); $removed += $k }
    }
    return ,$removed
}

# The exit-16 state transition of one candidate (D-3a / D-4), apart from the sweep's own side effects.
#   * RevertOk false: nothing changes; handled=$false and the run takes the generic exit-1 path
#     (the LAUNCH was counted, so it must be accounted as an ordinary failure).
#   * RevertOk true: handled=$true; retry_was_pending says a pending retry existed, so the caller
#     un-counts the retry launch (the launch was reverted); retry_kept says that entry is still in
#     place afterwards (false on a cap); the hold is recorded in the episode; cap=$true when that
#     hold used up the 6 h / 30 holds, in which case the episode is ended and the pending retry
#     dropped here (the caller writes the quarantine record).
# Pinned by tests/Test-NaysayerHold.ps1 'transition: ...'.
function Invoke-NaysayerHeldTransition {
    param([bool]$RevertOk, [hashtable]$HoldState, [hashtable]$PendingRetries, [string]$Key,
          [string]$Project, [string]$ThreadId, [hashtable]$Payload, [datetime]$NowUtc,
          [string[]]$EndedKeys = @())
    if (-not $RevertOk) {
        return @{ handled = $false; retry_was_pending = $false; retry_kept = $false; cap = $false; record = $null }
    }
    $wasPending = ($null -ne $PendingRetries -and $PendingRetries.ContainsKey($Key))
    $rec = Update-NaysayerHoldEpisode -State $HoldState -Key $Key -Project $Project -ThreadId $ThreadId `
        -Payload $Payload -NowUtc $NowUtc -EndedKeys $EndedKeys
    $cap = Test-NaysayerHoldCapReached -Record $rec -NowUtc $NowUtc
    if ($cap) {
        [void]$HoldState.Remove($Key)
        if ($null -ne $PendingRetries) { [void]$PendingRetries.Remove($Key) }
    }
    return @{ handled = $true; retry_was_pending = $wasPending; retry_kept = ($wasPending -and -not $cap)
              cap = $cap; record = $rec }
}
