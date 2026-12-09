# Scheduled PR-review sweep wiring (T-pr-review-threads-outlive-their-prs msg-11654 §3-§6, msg-11703).
#
# sweep.json section, absent by default (absent = off, nothing is spawned and the digest is unchanged):
#
#   "pr_review_sweep_scheduled": { "enabled": true, "close": false }
#
#   enabled  run the sweep once per digest, just before the digest is built, and add its section.
#   close    pass --enable, so passing ledgers are closed. false (or absent) = a dry run that still
#            writes the run record. msg-11654 §6: the first scheduled run on the real ledgers is a
#            dry run; close is switched on only after the naysayer reviews that step.
#
# A file or section that does not parse reads as enabled with close OFF: the run then refuses its
# own bad config loudly in the digest, and a typo can neither silence the section nor start closing.
#
# The Python side owns every rule (spirrow_mindwire.pr_review_sweep.scheduled_cli): the run record,
# the latch (a stopped run makes every later run dry until `clear-latch`), the 10-per-run cap.

function Get-PrReviewSweepScheduledSettings {
    param([Parameter(Mandatory)][string]$SweepConfigPath)
    $off = [PSCustomObject]@{ Enabled = $false; Close = $false }
    if (-not (Test-Path -LiteralPath $SweepConfigPath)) { return $off }
    try {
        $cfg = Get-Content -LiteralPath $SweepConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    catch { return [PSCustomObject]@{ Enabled = $true; Close = $false } }
    if ($null -eq $cfg -or -not ($cfg.PSObject.Properties.Name -contains 'pr_review_sweep_scheduled')) { return $off }
    $section = $cfg.pr_review_sweep_scheduled
    if ($section -isnot [System.Management.Automation.PSCustomObject]) { return [PSCustomObject]@{ Enabled = $true; Close = $false } }
    $enabled = $false
    if ($section.PSObject.Properties.Name -contains 'enabled') {
        $enabled = if ($section.enabled -is [bool]) { $section.enabled } else { $true }
    }
    # close is on ONLY for a literal JSON true: anything else is a dry run.
    $close = ($section.PSObject.Properties.Name -contains 'close') -and ($section.close -is [bool]) -and $section.close
    return [PSCustomObject]@{ Enabled = $enabled; Close = $close }
}

function Invoke-PrReviewSweepScheduledRun {
    param(
        [Parameter(Mandatory)][string]$SweepConfigPath,
        [Parameter(Mandatory)][string]$PrReviewSweepConfigPath,
        [Parameter(Mandatory)][scriptblock]$Invoke,
        [int]$TimeoutSeconds = 900
    )
    $s = Get-PrReviewSweepScheduledSettings -SweepConfigPath $SweepConfigPath
    if (-not $s.Enabled) { return $null }
    try {
        $arguments = @('-m', 'spirrow_mindwire.pr_review_sweep.scheduled_cli', 'run', '--config', $PrReviewSweepConfigPath)
        if ($s.Close) { $arguments += '--enable' }
        $r = & $Invoke $arguments $TimeoutSeconds 'pr-review-sweep'
        if (-not $r.ok) {
            Write-Log "pr-review-sweep: run did not complete ($($r.error)) — the digest section shows no record for it"
            return $null
        }
        Write-Log "pr-review-sweep: exit=$($r.code) close=$($s.Close) $("$($r.stderr)".Trim())"
        return $r.code
    }
    catch {
        Write-Log "pr-review-sweep failed ($($_.Exception.Message)) — sweep continues"
        return $null
    }
}

# The digest section: header, the module's `show` rows indented, trailing "". A `show` that could not
# run is shown, never dropped: a missing section would read as "nothing happened".
function Get-PrReviewSweepDigestLines {
    param(
        [Parameter(Mandatory)][string]$SweepConfigPath,
        [Parameter(Mandatory)][scriptblock]$Invoke,
        [int]$TimeoutSeconds = 120
    )
    $s = Get-PrReviewSweepScheduledSettings -SweepConfigPath $SweepConfigPath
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
    $mode = if ($s.Close) { 'close' } else { 'dry run' }
    return , (@("PR-review sweep ($mode):") + $rows + @(""))
}
