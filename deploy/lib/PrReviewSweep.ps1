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
# The section is validated as a unit. It is valid only when it is an object whose keys are a subset of
# {enabled, close} and each of those, when present, is a JSON boolean. Anything else -- a file that does
# not parse, a root that is not an object (a top-level array included: the JSON is read with
# -NoEnumerate so a one-element array is not unwrapped), a section that is not an object, an unknown key
# (keys are compared case-sensitively, so "CLOSE" is unknown), `"enabled": "false"`, `"close": "yes"` --
# is a CONFIG ERROR: the run is still made, always as a dry run (close forced OFF, whatever `close`
# says), and the error is printed as the first row of the digest section. So a typo can neither silence
# the section nor start closing. Pinned by tests/Test-PrReviewSweep.ps1 ('config error: ...' checks).
# (Gate round 3 @ 9ceec257 objection 5, ruled in msg-12171.)
#
# The settings are read ONCE per digest and the same object is passed to the run and to the digest
# lines, so a config replaced between the two cannot change one and not the other (advisory 10).
# The run's own outcome is passed to the digest lines too, so a run that timed out, failed to launch,
# or exited without a record is a row of its own, not hidden behind older records in `show`'s 24h
# window (objection 7, ruled in msg-12171).
#
# The Python side owns every rule (spirrow_mindwire.pr_review_sweep.scheduled_cli): the run record,
# the latch (a stopped run makes every later run dry until `clear-latch`), the 1..10-per-run cap,
# the unfinished-run marker and the state-directory lock.

function Get-PrReviewSweepJsonProperty {
    # The property named exactly $Name (case-sensitive), as @{ Found; Value }.
    param($Object, [string]$Name)
    $p = @($Object.PSObject.Properties | Where-Object { $_.Name -ceq $Name })
    if ($p.Count -eq 0) { return [PSCustomObject]@{ Found = $false; Value = $null } }
    return [PSCustomObject]@{ Found = $true; Value = $p[0].Value }
}

function Get-PrReviewSweepScheduledSettings {
    param([Parameter(Mandatory)][string]$SweepConfigPath)
    $off = [PSCustomObject]@{ Enabled = $false; Close = $false; Error = $null }
    $bad = { param([string]$Why) [PSCustomObject]@{ Enabled = $true; Close = $false; Error = $Why } }
    if (-not (Test-Path -LiteralPath $SweepConfigPath)) { return $off }
    try {
        $raw = Get-Content -LiteralPath $SweepConfigPath -Raw -Encoding UTF8
        $cfg = ConvertFrom-Json -InputObject $raw -NoEnumerate
    }
    catch { return (& $bad "sweep.json does not parse: $($_.Exception.Message)") }
    if ($null -eq $cfg -or $cfg -isnot [System.Management.Automation.PSCustomObject]) {
        return (& $bad "sweep.json root is not an object")
    }
    $sectionProp = Get-PrReviewSweepJsonProperty $cfg 'pr_review_sweep_scheduled'
    if (-not $sectionProp.Found) { return $off }
    $section = $sectionProp.Value
    if ($section -isnot [System.Management.Automation.PSCustomObject]) {
        return (& $bad "pr_review_sweep_scheduled is not an object")
    }
    $names = @($section.PSObject.Properties | ForEach-Object { $_.Name })
    $unknown = @($names | Where-Object { $_ -cnotin @('enabled', 'close') })
    if ($unknown.Count -gt 0) { return (& $bad "pr_review_sweep_scheduled has unknown key(s): $($unknown -join ', ')") }
    $values = @{}
    foreach ($k in @('enabled', 'close')) {
        $v = Get-PrReviewSweepJsonProperty $section $k
        if ($v.Found -and $v.Value -isnot [bool]) {
            return (& $bad "pr_review_sweep_scheduled.$k must be true or false, got '$($v.Value)'")
        }
        $values[$k] = $v.Found -and $v.Value
    }
    if (-not $values['enabled']) { return $off }
    return [PSCustomObject]@{ Enabled = $true; Close = [bool]$values['close']; Error = $null }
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
                $id = Get-PrReviewSweepJsonProperty $rec 'run_id'
                if ($id.Found -and $id.Value -is [string] -and $id.Value) { $runId = $id.Value }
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
    if (-not $RunOutcome.Completed) { return "  今回の実行: 完了せず ($($RunOutcome.Detail)) — 記録なし" }
    if (-not $RunOutcome.RunId) {
        return ("  今回の実行: exit=$($RunOutcome.Code), 記録なし" + $(if ($RunOutcome.Detail) { ": $($RunOutcome.Detail)" } else { '' }))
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
    $mode = if ($s.Close) { 'close' } else { 'dry run' }
    $errorRows = @()
    if ($s.Error) {
        $mode = 'dry run, CONFIG ERROR'
        $errorRows = @("  設定エラー: $($s.Error) — close は無効、dry run で実行")
    }
    $outcomeRow = Get-PrReviewSweepRunOutcomeRow $RunOutcome
    return , (@("PR-review sweep ($mode):") + $errorRows + @($outcomeRow) + $rows + @(""))
}
