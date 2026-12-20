# Scheduled PR-review sweep wiring (T-pr-review-threads-outlive-their-prs msg-11654 §3-§6, msg-11703).
#
# sweep.json section, absent by default (absent = off, nothing is spawned and the digest is unchanged):
#
#   "pr_review_sweep_scheduled": { "enabled": true, "close": false }
#
#   enabled  run the sweep once per digest, just before the digest is built, and add its section.
#   close    pass --enable: the run closes passing ledgers unless the latch is set. Turning it on in a
#            deployed sweep.json follows msg-11654 §6 (dry run on real data, review, Takahito's go).
#
# Validated: a file that does not parse, a root that is not an object (read with -NoEnumerate, so a
# one-element array is not unwrapped), a section that is not an object, an unknown key (keys compare
# case-sensitively, so "CLOSE" is unknown), or a value that is not a JSON boolean is a CONFIG ERROR:
# the run is made as a dry run (no --enable) and the error is the digest's first row. Pinned by
# Test-PrReviewSweep.ps1 ('config error' checks).
#
# The Python side owns every rule (spirrow_mindwire.pr_review_sweep.scheduled_cli): the run record,
# the latch (a stopped run makes every later run dry until `clear-latch`), the 1..10-per-run cap, the
# unfinished-run marker and the state-directory lock (a held lock exits 3).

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
#   Closing    that record's `closing` (a bool), or $null when it printed none
#   Enable     whether --enable was passed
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
        $enable = [bool]($s.Close -and -not $s.Error)
        $r = & $Invoke $arguments $TimeoutSeconds 'pr-review-sweep'
        if (-not $r.ok) {
            Write-Log "pr-review-sweep: run did not complete ($($r.error)) — the digest section says so"
            return [PSCustomObject]@{ Completed = $false; Code = $null; RunId = $null; Closing = $null; Enable = $enable; Detail = "$($r.error)" }
        }
        $runId = $null
        $closing = $null
        foreach ($line in @("$($r.stdout)" -split "`r?`n" | Where-Object { $_.Trim() -ne '' })) {
            try {
                $rec = ConvertFrom-Json -InputObject $line -NoEnumerate
                if ($rec -isnot [System.Management.Automation.PSCustomObject]) { continue }
                $id = Get-PrReviewSweepJsonProperty $rec 'run_id'
                if ($id.Found -and $id.Value -is [string] -and $id.Value) {
                    $runId = $id.Value
                    $c = Get-PrReviewSweepJsonProperty $rec 'closing'
                    $closing = if ($c.Found -and $c.Value -is [bool]) { $c.Value } else { $null }
                }
            }
            catch { }
        }
        $stderr = "$($r.stderr)".Trim()
        Write-Log "pr-review-sweep: exit=$($r.code) close=$($s.Close) run=$runId $stderr"
        return [PSCustomObject]@{ Completed = $true; Code = $r.code; RunId = $runId; Closing = $closing; Enable = $enable; Detail = $stderr }
    }
    catch {
        Write-Log "pr-review-sweep failed ($($_.Exception.Message)) — sweep continues"
        return [PSCustomObject]@{ Completed = $false; Code = $null; RunId = $null; Closing = $null; Enable = [bool]($s.Close -and -not $s.Error); Detail = "$($_.Exception.Message)" }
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

# The header mode (msg-12384 item 4), first rule that applies:
#   1 CONFIG ERROR                                  -> 'dry run, CONFIG ERROR'
#   2 --enable not passed (or no run)               -> 'dry run' (nothing can close without it)
#   3 --enable, and THIS run's record is evidenced  -> 'close' / 'dry run' from the record's `closing`
#   4 --enable, no evidence for this run            -> 'mode unknown'
# "Evidenced" = the run completed with an exit other than 4, printed a record with a run_id and a bool
# `closing`, and `show` succeeded and lists that run_id (the record is on disk). A record of an earlier
# run is never used. Pinned by Test-PrReviewSweep.ps1 ('mode:' checks).
function Get-PrReviewSweepHeaderMode {
    param($Settings, $RunOutcome, [bool]$ShowOk, [string[]]$ShowRows)
    if ($Settings.Error) { return 'dry run, CONFIG ERROR' }
    if ($null -eq $RunOutcome -or -not $RunOutcome.Enable) { return 'dry run' }
    $evidenced = $RunOutcome.Completed -and $RunOutcome.Code -ne 4 -and $RunOutcome.RunId -and
        $RunOutcome.Closing -is [bool] -and $ShowOk -and
        @($ShowRows | Where-Object { $_.TrimStart().StartsWith("$($RunOutcome.RunId) (") }).Count -gt 0
    if (-not $evidenced) { return 'mode unknown' }
    if ($RunOutcome.Closing) { return 'close' }
    return 'dry run'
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
    $showOk = $false
    try {
        $arguments = @('-m', 'spirrow_mindwire.pr_review_sweep.scheduled_cli', 'show')
        $r = & $Invoke $arguments $TimeoutSeconds 'pr-review-sweep-show'
        if (-not $r.ok) { $rows = @("  表示に失敗: $($r.error)") }
        elseif ($r.code -ne 0) { $rows = @("  表示に失敗: exit=$($r.code) $("$($r.stderr)".Trim())") }
        else {
            $rows = @("$($r.stdout)" -split "`r?`n" | Where-Object { $_.Trim() -ne '' } | ForEach-Object { "  $_" })
            if ($rows.Count -eq 0) { $rows = @("  表示に失敗: show printed nothing") } else { $showOk = $true }
        }
    }
    catch { $rows = @("  表示に失敗: $($_.Exception.Message)") }
    $mode = Get-PrReviewSweepHeaderMode -Settings $s -RunOutcome $RunOutcome -ShowOk $showOk -ShowRows $rows
    $errorRows = @()
    if ($s.Error) {
        $errorRows = @("  設定エラー: $($s.Error) — close は無効、dry run で実行")
    }
    $outcomeRow = Get-PrReviewSweepRunOutcomeRow $RunOutcome
    return , (@("PR-review sweep ($mode):") + $errorRows + @($outcomeRow) + $rows + @(""))
}
