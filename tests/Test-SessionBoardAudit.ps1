# Pin tests for deploy/lib/SessionBoardAudit.ps1 (T-session-board-rows-leak-without-host-crash D-3).
#
# What this file pins:
#   * Test-SessionBoardAuditDue: no / garbage / future stamp is due; under 1h is not; 1h is due
#   * Get-SessionBoardAuditNotices: one notice per row (key per uuid, signature = UTC day alone),
#     one per unreadable project; nothing for an empty row
#   * Invoke-SessionBoardAuditHourly: one probe per hour (a second tick in the hour runs nothing);
#     the stamp is written before the run, so a failed run still counts; a failure never throws
#   * with the sweep's own Send-NotificationIfChanged (taken from the wrapper by AST): a failed
#     send is recorded, so it is not retried the same day, and it is tried again the next day; the
#     suppression survives a restart (state saved and read back); go msg-11949
#   * wiring: the wrapper dot-sources the lib and calls it after the candidate loop, with the
#     bounded probe on `session-board-audit` and Send-NotificationIfChanged as the sender

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/SessionBoardAudit.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

# Stand-ins for the wrapper's helpers.
$script:logs = @()
function Write-Log { param([string]$Message) $script:logs += $Message }
function Get-JsonState {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return @{} }
    try { return (Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable) } catch { return @{} }
}
function Save-JsonState {
    param([string]$Path, [hashtable]$State)
    Set-Content -LiteralPath $Path -Value ($State | ConvertTo-Json -Depth 5) -Encoding utf8
}

# The sweep's own dedup, taken from the wrapper so the test exercises the real rule.
$sweepScript = Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1'
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
$functions = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in 'Test-NotificationSuppressed', 'Send-NotificationIfChanged') {
    $fn = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if ($null -eq $fn) { throw "function $name not found in the wrapper" }
    . ([scriptblock]::Create($fn.Extent.Text))
}
$script:deliveries = @()
$script:sendOk = $false
function Send-Notification {
    param([string]$Message)
    $script:deliveries += $Message
    if ($script:sendOk) { return 'sent' } else { return 'failed' }
}

$rowJson = '{"now": "x", "threshold_s": 6640.0, "rows": [' +
    '{"uuid": "u-1", "project": "p", "thread": "T-1", "identity": "Heisenberg", "started_at": "2026-12-11T00:00:00+00:00", "class": "unknown"},' +
    '{"uuid": "u-2", "project": "p", "thread": "T-2", "identity": "Heisenberg", "started_at": "2026-12-11T00:00:00+00:00", "class": "local_dead"}' +
    '], "unreadable": [{"project": "q", "detail": "list raised RuntimeError"}]}'
$stdout = "noise`nMINDWIRE_SESSION_BOARD_AUDIT $rowJson`n"

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("sb-audit-test-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $now = [datetime]::new(2026, 12, 11, 10, 0, 0, [System.DateTimeKind]::Utc)

    # --- Test-SessionBoardAuditDue ----------------------------------------------------------------
    Check 'no state is due' (Test-SessionBoardAuditDue -State @{} -NowUtc $now)
    Check 'garbage stamp is due' (Test-SessionBoardAuditDue -State @{ last_run_at = 'nope' } -NowUtc $now)
    Check 'future stamp is due' (Test-SessionBoardAuditDue -State @{ last_run_at = $now.AddHours(2).ToString('o') } -NowUtc $now)
    Check '59 min ago is not due' (-not (Test-SessionBoardAuditDue -State @{ last_run_at = $now.AddMinutes(-59).ToString('o') } -NowUtc $now))
    Check '1h ago is due' (Test-SessionBoardAuditDue -State @{ last_run_at = $now.AddHours(-1).ToString('o') } -NowUtc $now)
    Check '[datetime] stamp reads the same' (-not (Test-SessionBoardAuditDue -State @{ last_run_at = $now.AddMinutes(-5) } -NowUtc $now))

    # --- Get-SessionBoardAuditNotices -------------------------------------------------------------
    $n = Get-SessionBoardAuditNotices -Row (Get-SessionBoardAuditRow -Stdout $stdout) -NowUtc $now
    Check 'one notice per row and per unreadable project' ($n.Count -eq 3) "count=$($n.Count)"
    Check 'row key is per uuid' ($n[0].key -eq '__session_board_open__/u-1')
    Check 'row signature is the UTC day alone' ($n[0].signature -eq '2026-12-11' -and $n[1].signature -eq '2026-12-11')
    Check 'row class is in the message' ($n[0].message -match 'class=unknown' -and $n[1].message -match 'class=local_dead')
    Check 'local_dead names the recover command' ($n[1].message -match 'session-board-recover --uuid u-2')
    Check 'unreadable project notice' ($n[2].key -eq '__session_board_audit_unreadable__/q' -and $n[2].signature -eq '2026-12-11')
    $empty = Get-SessionBoardAuditNotices -Row (Get-SessionBoardAuditRow -Stdout 'MINDWIRE_SESSION_BOARD_AUDIT {"rows": [], "unreadable": []}') -NowUtc $now
    Check 'empty audit, no notice' ($empty.Count -eq 0)
    Check 'no prefixed line, no row' ($null -eq (Get-SessionBoardAuditRow -Stdout 'nothing here'))

    # --- Invoke-SessionBoardAuditHourly + the sweep's dedup ---------------------------------------
    $statePath = Join-Path $tmp 'session-board-audit.json'
    $notifyPath = Join-Path $tmp 'notified.json'
    $script:probes = 0
    $invoke = { param($t) $script:probes++; return @{ ok = $true; code = 0; stdout = $stdout } }
    $script:notify = @{}
    $send = { param($k, $sig, $m) Send-NotificationIfChanged -State $script:notify -Key $k -Signature $sig -Message $m }

    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath -NowUtc $now -Invoke $invoke -Send $send
    Check 'first tick runs the probe' ($script:probes -eq 1)
    Check 'first tick attempts every notice (sends fail)' ($script:deliveries.Count -eq 3) "deliveries=$($script:deliveries.Count)"
    Save-JsonState -Path $notifyPath -State $script:notify

    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath -NowUtc $now.AddMinutes(20) -Invoke $invoke -Send $send
    Check 'a second tick in the hour runs nothing' ($script:probes -eq 1)

    # Restart: the dedup state is read back from disk.
    $script:notify = Get-JsonState -Path $notifyPath
    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath -NowUtc $now.AddHours(1) -Invoke $invoke -Send $send
    Check 'next hour runs the probe again' ($script:probes -eq 2)
    Check 'same day after a failed send: suppressed, also after a restart' ($script:deliveries.Count -eq 3) "deliveries=$($script:deliveries.Count)"

    $script:sendOk = $true
    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath -NowUtc $now.AddDays(1) -Invoke $invoke -Send $send
    Check 'next UTC day: tried again' ($script:deliveries.Count -eq 6) "deliveries=$($script:deliveries.Count)"
    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath -NowUtc $now.AddDays(1).AddHours(1) -Invoke $invoke -Send $send
    Check 'same day after a delivered send: suppressed' ($script:deliveries.Count -eq 6)

    # PR #691 gate round 2 Obj-2-2: a row whose class changes within the UTC day (the conductor
    # died while its row stayed open) gets no second attempt that day, whether the first send
    # failed or was delivered; the next day it is tried again and the notice names the new class.
    foreach ($firstOk in @($false, $true)) {
        $script:sendOk = $firstOk
        $script:deliveries = @()
        $script:notify = @{}
        $sp = Join-Path $tmp ("transition-$firstOk.json")
        $alive = 'MINDWIRE_SESSION_BOARD_AUDIT {"rows": [{"uuid": "u-9", "project": "p", "thread": "T-9", "identity": "Heisenberg", "started_at": "2026-12-11T00:00:00+00:00", "class": "local_alive"}], "unreadable": []}'
        $deadRow = $alive.Replace('local_alive', 'local_dead')
        $null = Invoke-SessionBoardAuditHourly -StatePath $sp -NowUtc $now -Send $send -Invoke { param($t) @{ ok = $true; code = 0; stdout = $alive } }
        $null = Invoke-SessionBoardAuditHourly -StatePath $sp -NowUtc $now.AddHours(1) -Send $send -Invoke { param($t) @{ ok = $true; code = 0; stdout = $deadRow } }
        Check "same-day class change: no second attempt (first send ok=$firstOk)" ($script:deliveries.Count -eq 1 -and $script:deliveries[0] -match 'class=local_alive') "deliveries=$($script:deliveries.Count)"
        $null = Invoke-SessionBoardAuditHourly -StatePath $sp -NowUtc $now.AddDays(1) -Send $send -Invoke { param($t) @{ ok = $true; code = 0; stdout = $deadRow } }
        Check "class change: next UTC day names the new class (first send ok=$firstOk)" ($script:deliveries.Count -eq 2 -and $script:deliveries[1] -match 'class=local_dead') "deliveries=$($script:deliveries.Count)"
    }

    # A failed run still counts as the hour's run and never throws.
    $statePath2 = Join-Path $tmp 'session-board-audit-2.json'
    $script:probes = 0
    $bad = { param($t) $script:probes++; return @{ ok = $false; error = 'timeout' } }
    $r1 = Invoke-SessionBoardAuditHourly -StatePath $statePath2 -NowUtc $now -Invoke $bad -Send $send
    $null = Invoke-SessionBoardAuditHourly -StatePath $statePath2 -NowUtc $now.AddMinutes(5) -Invoke $bad -Send $send
    Check 'failed run: null, logged, stamped (one attempt an hour)' ($null -eq $r1 -and $script:probes -eq 1 -and ($script:logs -match 'session-board-audit: did not run').Count -ge 1)
    $throwing = { param($t) throw 'boom' }
    $r3 = Invoke-SessionBoardAuditHourly -StatePath (Join-Path $tmp 's3.json') -NowUtc $now -Invoke $throwing -Send $send
    Check 'a throw in the probe does not escape' ($null -eq $r3)

    # --- wiring -----------------------------------------------------------------------------------
    $src = Get-Content -LiteralPath $sweepScript -Raw
    Check 'wrapper dot-sources the lib' ($src.Contains(". (Join-Path `$PSScriptRoot 'lib/SessionBoardAudit.ps1')"))
    $calls = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-SessionBoardAuditHourly' }, $true)
    Check 'wrapper calls it once' (@($calls).Count -eq 1) "count=$(@($calls).Count)"
    $callText = if (@($calls).Count -ge 1) { $calls[0].Extent.Text } else { '' }
    Check 'probe runs session-board-audit with the projects' ($callText -match "'session-board-audit'" -and $callText -match 'auditProjectArgs')
    Check 'sender is Send-NotificationIfChanged' ($callText -match 'Send-NotificationIfChanged')
    $iWip = $src.IndexOf('Invoke-WipGcDaily -StatePath')
    $iAudit = $src.IndexOf('Invoke-SessionBoardAuditHourly -StatePath')
    Check 'called after the candidate loop, next to wip_gc' ($iWip -gt 0 -and $iAudit -gt $iWip)
}
finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }

if ($script:failures -gt 0) { Write-Host "$($script:failures) failed"; exit 1 }
Write-Host 'all passed'
