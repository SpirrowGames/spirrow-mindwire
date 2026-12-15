# Pin tests for deploy/lib/SessionBoardHolder.ps1 (T-session-board-row-orphaned-by-host-crash D-4).
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/SessionBoardHolder.ps1')

$failed = 0
function Assert-True([bool]$Cond, [string]$Name) {
    if ($Cond) { Write-Host "ok   $Name" } else { Write-Host "FAIL $Name"; $script:failed++ }
}

$dead = 'MINDWIRE_SESSION_BOARD_HOLDER {"class": "local_dead", "claimant": "c-1", "holder": "h-1", "hostname": "host-a", "identity": "Heisenberg", "project": "p", "thread": "T-1", "turn_id": "turn-9"}'
$unknown = 'MINDWIRE_SESSION_BOARD_HOLDER {"class": "unknown", "claimant": "c-1", "holder": "h-2", "hostname": null, "identity": "Heisenberg", "project": "p", "thread": "T-1", "turn_id": null}'

$n = Get-SessionBoardHolderNotices -Output @('noise', $dead, $unknown, $dead, 'MINDWIRE_SESSION_BOARD_HOLDER {broken')
Assert-True ($n.Count -eq 2) 'one notice per holder, broken lines skipped'
Assert-True ($n[0].key -eq '__session_board_holder__/h-1') 'key is per holder uuid'
Assert-True ($n[0].signature -eq 'local_dead') 'signature is the class'
Assert-True ($n[0].message -match 'slot-recover' -and $n[0].message -match 'turn-9' -and $n[0].message -match 'session-board-recover --uuid h-1') 'local_dead names both recover commands'
Assert-True ($n[1].signature -eq 'unknown' -and $n[1].message -match 'Conclair') 'unknown points at Conclair'
Assert-True ($n[1].message -notmatch 'recover') 'unknown suggests no recover command'

$none = Get-SessionBoardHolderNotices -Output @('conductor stopped: reason=no_progress_to_human rounds=0')
Assert-True ($none.Count -eq 0) 'no holder line, no notice'
$empty = Get-SessionBoardHolderNotices -Output @()
Assert-True ($empty.Count -eq 0) 'empty output'

# --- D-2 (T-session-board-rows-leak-without-host-crash): rows a run left open ---
$open1 = 'MINDWIRE_SESSION_BOARD_ROW_OPEN {"cause": "exit_unconfirmed", "exit_confirmed": null, "identity": "Heisenberg", "project": "p", "thread": "T-1", "uuid": "u-1"}'
$open2 = 'MINDWIRE_SESSION_BOARD_ROW_OPEN {"cause": "cleanup_incomplete", "exit_confirmed": null, "identity": "Heisenberg", "project": "p", "thread": "T-2", "uuid": "u-2"}'
$r = Get-SessionBoardRowOpenNotices -Output @('noise', $open1, $dead, $open2, $open1, 'MINDWIRE_SESSION_BOARD_ROW_OPEN {broken')
Assert-True ($r.Count -eq 2) 'row-open: one notice per uuid, broken and holder lines skipped'
Assert-True ($r[0].key -eq '__session_board_row_open__/u-1') 'row-open: key is per row uuid'
Assert-True ($r[0].signature -eq 'exit_unconfirmed' -and $r[1].signature -eq 'cleanup_incomplete') 'row-open: signature is the cause'
Assert-True ($r[0].message -match 'p/T-1 \(Heisenberg\)' -and $r[0].message -match 'u-1') 'row-open: message names the row'
Assert-True ((Get-SessionBoardHolderNotices -Output @($open1)).Count -eq 0) 'row-open lines are not holder notices'
Assert-True ((Get-SessionBoardRowOpenNotices -Output @()).Count -eq 0) 'row-open: empty output'

# A run that prints the line and then exits 1, captured exactly as the sweep captures `& $inner`.
$stubDir = Join-Path ([System.IO.Path]::GetTempPath()) ("sbrowopen-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stubDir | Out-Null
try {
    $stub = Join-Path $stubDir 'inner.ps1'
    Set-Content -LiteralPath $stub -Encoding utf8 -Value @(
        "Write-Output '$open1'",
        "Write-Error 'Traceback: adapter turn timeout' -ErrorAction Continue",
        'exit 1'
    )
    $inner = $stub
    $output = (& $inner *>&1) | ForEach-Object { "$_" }
    $code = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } else { 0 }
    $script:sent = @()
    $null = Send-SessionBoardRunNotices -Output $output -Send {
        param([string]$Key, [string]$Signature, [string]$Message)
        $script:sent += , @($Key, $Signature)
    }
    Assert-True ($code -eq 1) 'stub run exited 1'
    Assert-True ($script:sent.Count -eq 1 -and $script:sent[0][0] -eq '__session_board_row_open__/u-1') 'row-open notice survives a non-zero exit'
}
finally { Remove-Item -LiteralPath $stubDir -Recurse -Force -ErrorAction SilentlyContinue }

# --- PR #691 gate round 2 Obj-2-1: the sweep's send loop, through a sender typed like
# Send-NotificationIfChanged ([string] params). Each call is recorded as its own entry, so a nested
# array arriving as one call shows up as one call with a joined key, not as N flattened keys.
$script:calls = New-Object System.Collections.Generic.List[object]
$typedSend = {
    param([string]$Key, [string]$Signature, [string]$Message)
    $script:calls.Add([pscustomobject]@{ key = $Key; signature = $Signature; message = $Message })
}
$script:calls.Clear()
$sends = Send-SessionBoardRunNotices -Output @('conductor stopped: reason=adapter_error rounds=0') -Send $typedSend
Assert-True ($sends -eq 0 -and $script:calls.Count -eq 0) 'run notices: zero lines, zero sends'
$script:calls.Clear()
$sends = Send-SessionBoardRunNotices -Output @() -Send $typedSend
Assert-True ($sends -eq 0 -and $script:calls.Count -eq 0) 'run notices: empty output, zero sends'
$script:calls.Clear()
$sends = Send-SessionBoardRunNotices -Output @('noise', $open1, $open2) -Send $typedSend
Assert-True ($sends -eq 2 -and $script:calls.Count -eq 2) 'run notices: two rows, two independent sends'
Assert-True ($script:calls[0].key -eq '__session_board_row_open__/u-1' -and $script:calls[0].signature -eq 'exit_unconfirmed') 'run notices: first send carries only the first row'
Assert-True ($script:calls[1].key -eq '__session_board_row_open__/u-2' -and $script:calls[1].signature -eq 'cleanup_incomplete') 'run notices: second send carries only the second row'
Assert-True ($script:calls[0].message -match 'u-1' -and $script:calls[0].message -notmatch 'u-2') 'run notices: messages are not merged'
$script:calls.Clear()
$sends = Send-SessionBoardRunNotices -Output @($dead, $unknown, $open1) -Send $typedSend
Assert-True ($sends -eq 3 -and $script:calls.Count -eq 3) 'run notices: two holders and one row, three sends'
Assert-True ($script:calls[0].key -eq '__session_board_holder__/h-1' -and $script:calls[1].key -eq '__session_board_holder__/h-2' -and $script:calls[2].key -eq '__session_board_row_open__/u-1') 'run notices: holders then rows, one key each'

# Source order in the sweep: the row-open notices are sent after the run's output is captured and
# before any branch on $code, so no exit code can skip them.
$src = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1') -Raw
$iInner = $src.IndexOf('$output = (& $inner')
$iRowOpen = $src.IndexOf('Send-SessionBoardRunNotices -Output $output')
$iCodeAssign = $src.IndexOf('$code = ', $iInner)
$afterAssign = $src.IndexOf("`n", $iCodeAssign)
$firstCodeUse = [regex]::Match($src.Substring($afterAssign), '\$code\b')
Assert-True ($iInner -gt 0 -and $iRowOpen -gt $iInner) 'sweep: row-open notices read from the captured output'
Assert-True ($firstCodeUse.Success -and $iRowOpen -lt ($afterAssign + $firstCodeUse.Index)) 'sweep: row-open notices sent before any use of $code'
Assert-True ($src.Substring($iRowOpen, 300) -match 'Send-NotificationIfChanged') 'sweep: row-open notices go through Send-NotificationIfChanged'
Assert-True (-not ($src -match '@\(Get-SessionBoard(Holder|RowOpen)Notices')) 'sweep: no @(...) around a notice reader (nested-array send)'

if ($failed -gt 0) { Write-Host "$failed failed"; exit 1 }
Write-Host 'all passed'
