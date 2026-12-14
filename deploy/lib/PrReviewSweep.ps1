# Scheduled PR-review sweep wiring (T-pr-review-threads-outlive-their-prs msg-11654 §3-§6, msg-11703).
#
# sweep.json section, absent by default (absent = off, nothing is spawned and the digest is unchanged):
#
#   "pr_review_sweep_scheduled": { "enabled": true, "close": false }
#
#   enabled  run the sweep once per digest, just before the digest is built, and add its section.
#   close    pass --enable, which this release refuses (scheduled_cli.SCHEDULED_CLOSE_SHIPPED), so every
#            run is a dry run that writes the run record.
#
# Validated: a file that does not parse, a section that is not an object, an unknown key, or a value that
# is not a JSON boolean is a CONFIG ERROR (run made as a dry run, error is the digest's first row).
# Limits: key names match case-insensitively and a single-element root array is unwrapped; strict
# root-shape and key-case checks ship in the follow-up. --enable is refused in this release regardless,
# so no close can result. Pinned by Test-PrReviewSweep.ps1 ('config error' checks).
#
# The Python side owns every rule (spirrow_mindwire.pr_review_sweep.scheduled_cli): the run record,
# the latch (a stopped run makes every later run dry until `clear-latch`, refused in this release), the 1..10-per-run cap.

function Get-PrReviewSweepScheduledSettings {
    param([Parameter(Mandatory)][string]$SweepConfigPath)
    $off = [PSCustomObject]@{ Enabled = $false; Close = $false; Error = $null }
    $bad = { param([string]$Why) [PSCustomObject]@{ Enabled = $true; Close = $false; Error = $Why } }
    if (-not (Test-Path -LiteralPath $SweepConfigPath)) { return $off }
    try {
        $cfg = Get-Content -LiteralPath $SweepConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    catch { return (& $bad "sweep.json does not parse: $($_.Exception.Message)") }
    if ($null -eq $cfg -or $cfg -isnot [System.Management.Automation.PSCustomObject]) { return $off }
    if (-not ($cfg.PSObject.Properties.Name -contains 'pr_review_sweep_scheduled')) { return $off }
    $section = $cfg.pr_review_sweep_scheduled
    if ($section -isnot [System.Management.Automation.PSCustomObject]) {
        return (& $bad "pr_review_sweep_scheduled is not an object")
    }
    $names = @($section.PSObject.Properties | ForEach-Object { $_.Name })
    $unknown = @($names | Where-Object { $_ -notin @('enabled', 'close') })
    if ($unknown.Count -gt 0) { return (& $bad "pr_review_sweep_scheduled has unknown key(s): $($unknown -join ', ')") }
    foreach ($k in @('enabled', 'close')) {
        if ($names -contains $k -and $section.$k -isnot [bool]) {
            return (& $bad "pr_review_sweep_scheduled.$k must be true or false, got '$($section.$k)'")
        }
    }
    $enabled = ($names -contains 'enabled') -and $section.enabled
    if (-not $enabled) { return $off }
    $close = ($names -contains 'close') -and $section.close
    return [PSCustomObject]@{ Enabled = $true; Close = [bool]$close; Error = $null }
}

# One run. Returns $null when the sweep is off, else the outcome of THIS invocation:
#   Completed  the probe ran to an exit code (false: timed out, failed to launch, or threw)
#   Code       the exit code, when Completed
#   RunId      the run_id of the record the run printed, or $null when it printed none
#   Detail     the probe error, or the run's stderr
function Invoke-PrReviewSweepScheduledRun {
    param(
        [Parameter(Mandatory)]$Settings,
        [Parameter(Mandatory)][string]$PrReviewSweepConfigPath,
        [Parameter(Mandatory)][scriptblock]$Invoke,
        [int]$TimeoutSeconds = 900
    )
    $s = $Settings
    if (-not $s.Enabled) { return $null }
    if ($s.Error) { Write-Log "pr-review-sweep: CONFIG ERROR, running as a dry run: $($s.Error)" }
    try {
        $arguments = @('-m', 'spirrow_mindwire.pr_review_sweep.scheduled_cli', 'run', '--config', $PrReviewSweepConfigPath)
        if ($s.Close) { $arguments += '--enable' }
        $r = & $Invoke $arguments $TimeoutSeconds 'pr-review-sweep'
        if (-not $r.ok) {
            Write-Log "pr-review-sweep: run did not complete ($($r.error)) — the digest section says so"
            return [PSCustomObject]@{ Completed = $false; Code = $null; RunId = $null; Detail = "$($r.error)" }
        }
        $runId = $null
        foreach ($line in @("$($r.stdout)" -split "`r?`n" | Where-Object { $_.Trim() -ne '' })) {
            try {
                $rec = ConvertFrom-Json -InputObject $line -NoEnumerate
                if ($rec -is [System.Management.Automation.PSCustomObject] -and $rec.run_id -is [string] -and $rec.run_id) { $runId = $rec.run_id }
            }
            catch { }
        }
        $stderr = "$($r.stderr)".Trim()
        Write-Log "pr-review-sweep: exit=$($r.code) close=$($s.Close) run=$runId $stderr"
        return [PSCustomObject]@{ Completed = $true; Code = $r.code; RunId = $runId; Detail = $stderr }
    }
    catch {
        Write-Log "pr-review-sweep failed ($($_.Exception.Message)) — sweep continues"
        return [PSCustomObject]@{ Completed = $false; Code = $null; RunId = $null; Detail = "$($_.Exception.Message)" }
    }
}

# The row for this digest's own run (objection 7). Always one row when the sweep is on.
function Get-PrReviewSweepRunOutcomeRow {
    param($RunOutcome)
    if ($null -eq $RunOutcome) { return "  今回の実行: 結果なし (run が呼ばれていない)" }
    if (-not $RunOutcome.Completed) { return "  今回の実行: 完了せず ($($RunOutcome.Detail))" }
    if (-not $RunOutcome.RunId) {
        return ("  今回の実行: exit=$($RunOutcome.Code)" + $(if ($RunOutcome.Detail) { ": $($RunOutcome.Detail)" } else { '' }))
    }
    $row = "  今回の実行: $($RunOutcome.RunId) exit=$($RunOutcome.Code)"
    if ($RunOutcome.Code -ne 0 -and $RunOutcome.Detail) { $row += " $($RunOutcome.Detail)" }
    return $row
}

# The digest section: header, this run's outcome row, the module's `show` rows indented, trailing "".
# A `show` that could not run is shown, never dropped: a missing section would read as "nothing happened".
function Get-PrReviewSweepDigestLines {
    param(
        [Parameter(Mandatory)]$Settings,
        $RunOutcome,
        [Parameter(Mandatory)][scriptblock]$Invoke,
        [int]$TimeoutSeconds = 120
    )
    $s = $Settings
    if (-not $s.Enabled) { return , @() }
    $rows = @()
    try {
        $arguments = @('-m', 'spirrow_mindwire.pr_review_sweep.scheduled_cli', 'show')
        $r = & $Invoke $arguments $TimeoutSeconds 'pr-review-sweep-show'
        if (-not $r.ok) { $rows = @("  表示に失敗: $($r.error)") }
        elseif ($r.code -ne 0) { $rows = @("  表示に失敗: exit=$($r.code) $("$($r.stderr)".Trim())") }
        else {
            $rows = @("$($r.stdout)" -split "`r?`n" | Where-Object { $_.Trim() -ne '' } | ForEach-Object { "  $_" })
            if ($rows.Count -eq 0) { $rows = @("  表示に失敗: show printed nothing") }
        }
    }
    catch { $rows = @("  表示に失敗: $($_.Exception.Message)") }
    $mode = 'dry run'
    $errorRows = @()
    if ($s.Error) {
        $mode = 'dry run, CONFIG ERROR'
        $errorRows = @("  設定エラー: $($s.Error) — close は無効、dry run で実行")
    }
    $outcomeRow = Get-PrReviewSweepRunOutcomeRow $RunOutcome
    return , (@("PR-review sweep ($mode):") + $errorRows + @($outcomeRow) + $rows + @(""))
}
