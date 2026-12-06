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

if ($failed -gt 0) { Write-Host "$failed failed"; exit 1 }
Write-Host 'all passed'
