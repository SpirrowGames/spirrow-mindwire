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
#   * gate round 3 @ 9ceec257 (msg-12171): a top-level array and a wrong-case key are CONFIG ERRORs
#     (objection 5); the digest carries a row for THIS run's outcome, even when `show` reports an
#     older success (objection 7); the settings are read once and passed to both calls (advisory 10)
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
        'singleton root array + close true' = @('[{"pr_review_sweep_scheduled": {"enabled": true, "close": true}}]', 'root is not an object')
        'upper-case CLOSE true'        = @('{"pr_review_sweep_scheduled": {"enabled": true, "CLOSE": true}}', 'unknown key')
        'upper-case ENABLED + close'   = @('{"pr_review_sweep_scheduled": {"ENABLED": true, "close": true}}', 'unknown key')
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
    Check 'outcome: timeout row shown before older history' ($lines[1] -like '*今回の実行: 完了せず (timed out after 900s)*記録なし*') "got '$($lines[1])'"
    Check 'outcome: older success still listed' ($lines[2] -like '*20261208T000000Z-aaaaaaaa*')

    $noRecord = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 2; stdout = ''; stderr = 'scheduled_cli: config missing' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $noRecord -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: exit 2 with no record shown' ($lines[1] -eq '  今回の実行: exit=2, 記録なし: scheduled_cli: config missing') "got '$($lines[1])'"

    $locked = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 3; stdout = ''; stderr = 'scheduled_cli: another run or clear holds the lock' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $locked -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: lock held (exit 3, no record) shown' ($lines[1] -like '*exit=3, 記録なし*holds the lock*') "got '$($lines[1])'"

    $recorded = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) return [PSCustomObject]@{ ok = $true; code = 0; stdout = '{"run_id": "20261209T000000Z-bbbbbbbb", "stopped": false}'; stderr = '' } }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $recorded -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: recorded run named' ($lines[1] -eq '  今回の実行: 20261209T000000Z-bbbbbbbb exit=0') "got '$($lines[1])'"

    $thrown = Invoke-PrReviewSweepScheduledRun -Settings $on -PrReviewSweepConfigPath $cfg -Invoke { param($a, $t, $l) throw 'uv not found' }
    $lines = @(Get-PrReviewSweepDigestLines -Settings $on -RunOutcome $thrown -Invoke $okShow | ForEach-Object { $_ })
    Check 'outcome: launch failure shown' ($lines[1] -like '*完了せず (uv not found)*') "got '$($lines[1])'"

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
