# Scheduled PR-review sweep wiring (T-pr-review-threads-outlive-their-prs msg-11654 §3-§6).
#
# What this file pins:
#   * Get-PrReviewSweepScheduledSettings: absent file / key / enabled are off; close is on ONLY for a
#     literal true with a literal enabled true; the section is validated as a unit, and any invalid
#     file, section, key or value is a CONFIG ERROR: enabled, close OFF, Error set
#   * a config error is shown in the digest section and the run is a dry run (no --enable)
#   * Invoke-PrReviewSweepScheduledRun: off spawns nothing; on runs `run --config <file>` once, and
#     adds --enable only when close is true
#   * Get-PrReviewSweepDigestLines: off returns nothing and spawns nothing; on frames `show` rows as
#     the section; a `show` that fails is shown, never dropped
#   * wiring: the wrapper dot-sources the lib, runs the sweep before the digest, and adds the section
#   * gate round 3 @ 9ceec257 (msg-12171): the digest carries a row for THIS run's outcome, even when
#     `show` reports an older success (objection 7); the settings are read once and passed to both
#     calls (advisory 10)
#   * strict config (round 3 #5): a non-object root (a one-element array included) and a key in another
#     case ("CLOSE", "ENABLED") are CONFIG ERRORs, through to the digest, with no --enable
#   * header mode (msg-12384 item 4): dry run without --enable; with --enable, from THIS run's evidenced
#     record, else 'mode unknown' (timeout, exit 4, show failing, only an older record); a record #683
#     wrote (enable_refused) still reads
#   * a held state lock (exit 3) is shown as this run's outcome
#
# Repo convention: plain pwsh with a Check helper, not Pester.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/PrReviewSweep.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

$script:logs = @()
function Write-Log { param([string]$Message) $script:logs += $Message }

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("pr-review-sweep-test-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    function Write-Sweep { param([string]$Text) $p = Join-Path $tmp 'sweep.json'; Set-Content -LiteralPath $p -Value $Text -Encoding UTF8; return $p }
    function S { param([string]$Text) return Get-PrReviewSweepScheduledSettings -SweepConfigPath (Write-Sweep $Text) }

    $m = Get-PrReviewSweepScheduledSettings -SweepConfigPath (Join-Path $tmp 'nope.json')
    Check 'missing file is off' (-not $m.Enabled -and -not $m.Close)
    Check 'no key is off' (-not (S '{"clones": {}}').Enabled)
    Check 'no enabled is off' (-not (S '{"pr_review_sweep_scheduled": {}}').Enabled)
    Check 'enabled false is off' (-not (S '{"pr_review_sweep_scheduled": {"enabled": false, "close": true}}').Enabled)
    $x = S '{"pr_review_sweep_scheduled": {"enabled": true}}'
    Check 'enabled true, close absent: dry run' ($x.Enabled -and -not $x.Close)
    Check 'valid dry run has no error' ($null -eq $x.Error)
    $x = S '{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}'
    Check 'close true: closes' ($x.Enabled -and $x.Close -and $null -eq $x.Error)
    $x = S '{"pr_review_sweep_scheduled": {"enabled": false, "close": false}}'
    Check 'enabled false, close false: off, no error' (-not $x.Enabled -and $null -eq $x.Error)

    # config errors: enabled, close OFF, Error names the problem
    $cases = [ordered]@{
        'unparseable file'             = @('{not json', 'does not parse')
        'non-object section'           = @('{"pr_review_sweep_scheduled": true}', 'not an object')
        'close not a literal bool'     = @('{"pr_review_sweep_scheduled": {"enabled": true, "close": "yes"}}', 'close must be')
        'enabled string "false" + close true' = @('{"pr_review_sweep_scheduled": {"enabled": "false", "close": true}}', 'enabled must be')
        'enabled 1 + close true'       = @('{"pr_review_sweep_scheduled": {"enabled": 1, "close": true}}', 'enabled must be')
        'close null'                   = @('{"pr_review_sweep_scheduled": {"enabled": true, "close": null}}', 'close must be')
        'unknown key + close true'     = @('{"pr_review_sweep_scheduled": {"enabled": true, "close": true, "cap": 50}}', 'unknown key')
        'root array of one object'     = @('[{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}]', 'root is not an object')
        'root scalar'                  = @('true', 'root is not an object')
        'CLOSE in upper case'          = @('{"pr_review_sweep_scheduled": {"enabled": true, "CLOSE": true}}', 'unknown key')
        'ENABLED in upper case'        = @('{"pr_review_sweep_scheduled": {"ENABLED": true, "close": true}}', 'unknown key')
    }
    foreach ($name in $cases.Keys) {
        $x = S $cases[$name][0]
        Check "config error: $name -> enabled, close off" ($x.Enabled -and -not $x.Close)
        Check "config error: $name -> error named" ("$($x.Error)" -like "*$($cases[$name][1])*") "got '$($x.Error)'"
    }

    $script:invoked = @()
    $fake = { param($a, $t, $l) $script:invoked += , @($a); return [PSCustomObject]@{ ok = $true; code = 0; stdout = "no runs in the last 24h`nrecords: x"; stderr = '' } }
    $cfg = Join-Path $tmp 'pr_review_sweep.json'

    $null = Invoke-PrReviewSweepScheduledRun -Settings (S '{}') -PrReviewSweepConfigPath $cfg -Invoke $fake
    Check 'run off: nothing is spawned' ($script:invoked.Count -eq 0)

    $null = Invoke-PrReviewSweepScheduledRun -Settings (S '{"pr_review_sweep_scheduled": {"enabled": true}}') -PrReviewSweepConfigPath $cfg -Invoke $fake
    $a0 = if ($script:invoked.Count -ge 1) { $script:invoked[0] -join ' ' } else { '' }
    Check 'dry run: one call' ($script:invoked.Count -eq 1)
    Check 'dry run: run --config' ($a0 -eq "-m spirrow_mindwire.pr_review_sweep.scheduled_cli run --config $cfg")

    $script:invoked = @()
    $null = Invoke-PrReviewSweepScheduledRun -Settings (S '{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}') -PrReviewSweepConfigPath $cfg -Invoke $fake
    Check 'close: --enable passed' ((($script:invoked[0]) -join ' ') -like '* --enable')

    $script:invoked = @()
    $null = Invoke-PrReviewSweepScheduledRun -Settings (S '{"pr_review_sweep_scheduled": {"enabled": "false", "close": true}}') -PrReviewSweepConfigPath $cfg -Invoke $fake
    Check 'config error: run is made, without --enable' ($script:invoked.Count -eq 1 -and -not ((($script:invoked[0]) -join ' ') -like '*--enable*'))
    Check 'config error: logged' (@($script:logs | Where-Object { $_ -like '*CONFIG ERROR*' }).Count -ge 1)

    $script:invoked = @()
    $lines = @(Get-PrReviewSweepDigestLines -Settings (S '{"pr_review_sweep_scheduled": {"enabled": "false", "close": true}}') -Invoke $fake | ForEach-Object { $_ })
    Check 'config error: header says so' ($lines[0] -eq 'PR-review sweep (dry run, CONFIG ERROR):') "got '$($lines[0])'"
    Check 'config error: first row names it' ($lines[1] -like '*設定エラー*enabled must be*')
    Check 'config error: outcome row follows' ($lines[2] -like '  今回の実行:*')
    Check 'config error: show rows still follow' ($lines[3] -eq '  no runs in the last 24h')

    $script:invoked = @()
    $lines = @(Get-PrReviewSweepDigestLines -Settings (S '{not json') -Invoke $fake | ForEach-Object { $_ })
    Check 'config error: unparseable file shown in digest' ($lines[1] -like '*設定エラー*does not parse*')

    $script:invoked = @()
    $lines = @(Get-PrReviewSweepDigestLines -Settings (S '{}') -Invoke $fake | ForEach-Object { $_ })
    Check 'digest off: no lines, nothing spawned' (@($lines).Count -eq 0 -and $script:invoked.Count -eq 0)

    $lines = @(Get-PrReviewSweepDigestLines -Settings (S '{"pr_review_sweep_scheduled": {"enabled": true}}') -Invoke $fake | ForEach-Object { $_ })
    Check 'digest on: header names the mode' ($lines[0] -eq 'PR-review sweep (dry run):')
    Check 'digest on: show called' ((($script:invoked[0]) -join ' ') -eq '-m spirrow_mindwire.pr_review_sweep.scheduled_cli show')
    Check 'digest on: outcome row without a run outcome' ($lines[1] -like '  今回の実行: 結果なし*')
    Check 'digest on: rows indented' ($lines[2] -eq '  no runs in the last 24h')
    Check 'digest on: trailing blank' ($lines[-1] -eq '')

    $failing = { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 2; stdout = ''; stderr = 'bad' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings (S '{"pr_review_sweep_scheduled": {"enabled": true}}') -Invoke $failing | ForEach-Object { $_ })
    Check 'digest: failed show is shown' ($lines[2] -like '*表示に失敗: exit=2 bad*')

    # objection 7: this run's outcome is a row of its own, even when `show` lists an older success
    $okShow = { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 0; stdout = "20261208T000000Z-aaaaaaaa (close): closed 1, not closed 0`nrecords: x"; stderr = '' } }
    $on = S '{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}'
    $timedOut = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $false; error = 'timed out after 900s' } }
    Check 'outcome: timeout is not completed' ($null -ne $timedOut -and -not $timedOut.Completed)
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $timedOut -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: timeout row shown before older history' ($lines[1] -like '*今回の実行: 完了せず (timed out after 900s)*' -and $lines[1] -notlike '*記録なし*') "got '$($lines[1])'"
    Check 'mode: timeout with --enable is unknown, not the older close' ($lines[0] -eq 'PR-review sweep (mode unknown):') "got '$($lines[0])'"
    Check 'outcome: older success still listed' ($lines[2] -like '*20261208T000000Z-aaaaaaaa*')

    $noRecord = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 2; stdout = ''; stderr = 'scheduled_cli: config missing' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $noRecord -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: exit 2 with no record shown' ($lines[1] -eq '  今回の実行: exit=2: scheduled_cli: config missing' -and $lines[1] -notlike '*記録なし*') "got '$($lines[1])'"

    $recorded = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 0; stdout = '{"run_id": "20261209T000000Z-bbbbbbbb", "stopped": false}'; stderr = '' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $recorded -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: recorded run named' ($lines[1] -eq '  今回の実行: 20261209T000000Z-bbbbbbbb exit=0') "got '$($lines[1])'"

    $thrown = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) throw 'uv not found' }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $thrown -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: launch failure shown' ($lines[1] -like '*完了せず (uv not found)*') "got '$($lines[1])'"

    # strict config through the digest (msg-12242 item 5): CONFIG ERROR header, no --enable
    foreach ($text in @('[{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}]', '{"pr_review_sweep_scheduled": {"enabled": true, "CLOSE": true}}')) {
        $st = S $text
        $script:invoked = @()
        $o = Invoke-PrReviewSweepScheduledRun -Settings $st -PrReviewSweepConfigPath $cfg -Invoke $fake
        $lines = @(Get-PrReviewSweepDigestLines -Settings $st -RunOutcome $o -Invoke $fake | ForEach-Object { $_ })
        Check "config error through digest: $text -> no --enable" ($script:invoked.Count -eq 2 -and -not ((($script:invoked[0]) -join ' ') -like '*--enable*'))
        Check "config error through digest: $text -> header" ($lines[0] -eq 'PR-review sweep (dry run, CONFIG ERROR):') "got '$($lines[0])'"
        Check "config error through digest: $text -> error row" ($lines[1] -like '*設定エラー*')
    }

    # header mode (msg-12384 item 4). A close is simulated before each failure: the run printed closing=true.
    $closed = '{"run_id": "20261209T000000Z-cccccccc", "closing": true, "stopped": false}'
    $showThis = { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 0; stdout = "20261209T000000Z-cccccccc (close): closed 1, not closed 0`nrecords: x"; stderr = '' } }
    $showFails = { param($a, $t, $l) return [PSCustomObject]@{ ok = $false; error = 'timed out after 120s' } }
    function Mode { param($Settings, $Outcome, $Show) return @(Get-PrReviewSweepDigestLines -Settings $Settings -RunOutcome $Outcome -Invoke $Show | ForEach-Object { $_ })[0] }
    function Out { param($Settings, [int]$Code, [string]$Stdout, [string]$Stderr = '') return Invoke-PrReviewSweepScheduledRun -Settings $Settings -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = $Code; stdout = $Stdout; stderr = $Stderr } }.GetNewClosure() }
    $dry = S '{"pr_review_sweep_scheduled": {"enabled": true}}'
    Check 'mode: this run evidenced, closing true -> close' ((Mode $on (Out $on 0 $closed) $showThis) -eq 'PR-review sweep (close):')
    Check 'mode: exit 4 after a close -> unknown' ((Mode $on (Out $on 4 $closed 'scheduled_cli: record append failed') $showThis) -eq 'PR-review sweep (mode unknown):')
    Check 'mode: show failing after a close -> unknown' ((Mode $on (Out $on 0 $closed) $showFails) -eq 'PR-review sweep (mode unknown):')
    Check 'mode: timeout after a close -> unknown' ((Mode $on $timedOut $showThis) -eq 'PR-review sweep (mode unknown):')
    $other = '{"run_id": "20261209T000000Z-dddddddd", "closing": false, "stopped": false}'
    Check 'mode: only an older record in show -> unknown' ((Mode $on (Out $on 0 $other) $okShow) -eq 'PR-review sweep (mode unknown):')
    Check 'mode: record without closing -> unknown' ((Mode $on (Out $on 0 '{"run_id": "20261209T000000Z-cccccccc"}') $showThis) -eq 'PR-review sweep (mode unknown):')
    Check 'mode: no --enable -> dry run, even when show fails' ((Mode $dry (Out $dry 0 '{"run_id": "20261209T000000Z-cccccccc", "closing": false}') $showFails) -eq 'PR-review sweep (dry run):')
    Check 'mode: no run outcome without --enable -> dry run' ((Mode $dry $null $showThis) -eq 'PR-review sweep (dry run):')

    # a record #683 wrote: closing false, enable_refused. Read for its row, and for this run's mode.
    $refusedText = 'scheduled closing ships in the follow-up PR (T-pr-review-threads-outlive-their-prs round 3 #2/#3/#4/#5/#8)'
    $hist = '{"run_id": "20261209T220000Z-683683aa", "requested_enable": true, "closing": false, "stopped": false, "enable_refused": "' + $refusedText + '"}'
    $showHist = { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 0; stdout = "20261209T220000Z-683683aa (dry run): closed 0, not closed 0`n  enable refused: $refusedText`nrecords: x"; stderr = '' } }.GetNewClosure()
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome (Out $on 0 $hist) -Invoke $showHist | ForEach-Object { $_ })
    Check 'historical #683 record: mode from its closing' ($lines[0] -eq 'PR-review sweep (dry run):') "got '$($lines[0])'"
    Check 'historical #683 record: enable refused row still shown' (@($lines | Where-Object { $_ -eq "    enable refused: $refusedText" }).Count -eq 1)
    $lines = @(Get-PrReviewSweepDigestLines -Settings $dry -RunOutcome $null -Invoke $showHist | ForEach-Object { $_ })
    Check 'historical #683 record: row shown independent of this run' (@($lines | Where-Object { $_ -like '*enable refused:*' }).Count -eq 1)

    # a held state lock: exit 3, no record, stderr names it
    $locked = Out $on 3 '' 'scheduled_cli: another run or clear holds the lock'
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $locked -Invoke $okShow | ForEach-Object { $_ })
    Check 'lock held: outcome row names it' ($lines[1] -eq '  今回の実行: exit=3: scheduled_cli: another run or clear holds the lock') "got '$($lines[1])'"
    Check 'lock held: mode unknown' ($lines[0] -eq 'PR-review sweep (mode unknown):')

    $wrapper = Get-Content -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1') -Raw -Encoding UTF8
    Check 'wiring: lib dot-sourced' ($wrapper -match "lib/PrReviewSweep\.ps1")
    $runAt = $wrapper.IndexOf('Invoke-PrReviewSweepScheduledRun')
    $digestAt = $wrapper.IndexOf('$digestArgs = @{')
    Check 'wiring: run happens before the digest is built' ($runAt -gt 0 -and $runAt -lt $digestAt)
    Check 'wiring: settings read once, passed to both calls' (([regex]::Matches($wrapper, 'Get-PrReviewSweepScheduledSettings')).Count -eq 1 -and $wrapper -match [regex]::Escape('Invoke-PrReviewSweepScheduledRun -Settings $prReviewSweepSettings') -and $wrapper -match [regex]::Escape('Get-PrReviewSweepDigestLines -Settings $prReviewSweepSettings'))
    Check 'wiring: this run''s outcome reaches the digest' ($wrapper -match [regex]::Escape('-RunOutcome $prReviewSweepOutcome'))
    Check 'wiring: section joins the digest' ($wrapper -match [regex]::Escape('$threadRefsDigestLines + $prReviewSweepDigestLines +'))
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

if ($script:failures -gt 0) { Write-Host "$($script:failures) failure(s)"; exit 1 }
Write-Host "all passed"
exit 0
