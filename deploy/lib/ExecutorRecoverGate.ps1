# deploy/lib/ExecutorRecoverGate.ps1 — the sweep's reading of `mindwire executor-recover`
# (ADR-2026-10-09-23 unit 4c-3b, unit 4; thread msg-12683 Obj-24-3/5, msg-12689 Obj-27-4).
#
# The rule: any non-zero exit of executor-recover — 10 or any other value — means NO launch this
# tick, local or remote. Get-ExecutorRecoverVerdict is the one place that turns the exit code and
# the command's output into that answer and the log line. Pinned by
# tests/Test-ExecutorRecoverGate.ps1.
#
# Exit 10 carries one of exactly four stop reasons, on an output line `stop-reason=<reason>`:
#   inflight-row             — a row is still in the inflight ledger after recovery. The only
#                              values it may show are the executor name and the run id.
#   marker-absent            — the `*` marker with reason=absent (or no inflight file at all).
#   marker-corrupt           — the `*` marker with reason=corrupt, or an unreadable inflight file.
#   remote-ledger-unreadable — state/remote-dispatch-ledger.json cannot be read.
# Exit 10 with no recognised reason, and any other non-zero exit, still stop the launch; their log
# line names only the exit code (no command output is echoed, so no value can leak through it).
#
# Join with the sweep's existing launch permission is AND (Join-LaunchPermission): either one
# refusing means no launch. deploy/run-conductor-scheduled.ps1 calls Invoke-ExecutorRecoverGate once
# per tick, before its candidate loop.
#
# Off/on is read here, on the PS side, so that a broken CLI cannot stop launches on a host where
# executor_recover is off (INV-0, thread msg-13988). Both sides read the same file: the sweep passes
# its own $configPath to the CLI as --config. Only the TOML literals `true` / `false` are accepted
# (the values the Python loader turns into a bool); any other value is refused here instead of being
# read as off. If the PS side reads on but the CLI answers not_configured (the two readings differ),
# that is a stop (reason=config-mismatch), never a launch (msg-13988 Einstein advisory 1).
# Pinned by tests/Test-ExecutorRecoverGate.ps1.

$script:ExecutorRecoverStopReasons = @('inflight-row', 'marker-absent', 'marker-corrupt', 'remote-ledger-unreadable')

function Get-ExecutorRecoverStopReasons { return , @($script:ExecutorRecoverStopReasons) }

function Get-ExecutorRecoverVerdict {
    param([int]$ExitCode, [string[]]$Output = @())
    if ($ExitCode -eq 0) { return [pscustomobject]@{ Allowed = $true; Reason = $null; LogLine = $null } }
    if ($ExitCode -eq 10) {
        foreach ($line in $Output) {
            if ($line -cmatch '^stop-reason=(?<r>[a-z-]+)(?<rest>.*)$' -and $script:ExecutorRecoverStopReasons -ccontains $Matches.r) {
                $reason = $Matches.r
                $rest = $Matches.rest
                $log = "executor-recover-stop reason=$reason"
                if ($reason -eq 'inflight-row') {
                    $exe = if ($rest -cmatch '(?:^|\s)executor=(?<e>[A-Za-z0-9._-]+)(?:\s|$)') { $Matches.e } else { '?' }
                    $run = if ($rest -cmatch '(?:^|\s)run_id=(?<i>[A-Za-z0-9._:-]+)(?:\s|$)') { $Matches.i } else { '?' }
                    $log = "$log executor=$exe run_id=$run"
                }
                return [pscustomobject]@{ Allowed = $false; Reason = $reason; LogLine = $log }
            }
        }
        return [pscustomobject]@{ Allowed = $false; Reason = $null; LogLine = "executor-recover-stop exit=10 reason=unrecognised" }
    }
    return [pscustomobject]@{ Allowed = $false; Reason = $null; LogLine = "executor-recover-stop exit=$ExitCode" }
}

function Join-LaunchPermission {
    param([bool]$ExistingAllowed, $Verdict)
    return ($ExistingAllowed -and [bool]$Verdict.Allowed)
}

# Strip one TOML line to its code: comments dropped, string values replaced by S (key strings are
# kept raw so a quoted key stays visible). $State.ml carries an open multi-line string between
# lines. Returns @{ code; eq } where eq is the index of the first '=' outside strings, or -1.
function ConvertTo-TomlLineCode {
    param([string]$Line, [hashtable]$State)
    $sb = [System.Text.StringBuilder]::new()
    $eq = -1
    $i = 0
    $n = $Line.Length
    if ($State.ml) {
        $end = $Line.IndexOf($State.ml)
        if ($end -lt 0) { return @{ code = ''; eq = -1 } }
        $i = $end + 3
        $State.ml = $null
        $null = $sb.Append('S')
    }
    while ($i -lt $n) {
        $c = $Line[$i]
        if ($c -eq '#') { break }
        if ($c -eq '"' -or $c -eq "'") {
            $q3 = ([string]$c) * 3
            if ($i + 3 -le $n -and $Line.Substring($i, 3) -eq $q3) {
                $end = $Line.IndexOf($q3, $i + 3)
                $null = $sb.Append('S')
                if ($end -lt 0) { $State.ml = $q3; break }
                $i = $end + 3
                continue
            }
            $j = $i + 1
            while ($j -lt $n) {
                if ($c -eq '"' -and $Line[$j] -eq '\') { $j += 2; continue }
                if ($Line[$j] -eq $c) { break }
                $j++
            }
            $stop = [Math]::Min($j + 1, $n)
            if ($eq -lt 0) { $null = $sb.Append($Line.Substring($i, $stop - $i)) } else { $null = $sb.Append('S') }
            $i = $stop
            continue
        }
        if ($c -eq '=' -and $eq -lt 0) { $eq = $sb.Length }
        $null = $sb.Append($c)
        $i++
    }
    return @{ code = $sb.ToString(); eq = $eq }
}

# [executor_pool].executor_recover from the mindwire.toml at $ConfigPath: 'on', 'off', or
# 'ambiguous'. 'off' when the file is absent or nothing in it can be that key; comments and
# string values never count (PR-gate round 1, obj 3). 'ambiguous' when a key, table header or
# value could spell the key in a way this reader does not decode — a quoted or escaped key at
# the top level or in [executor_pool], a dotted key, an inline table (obj 2); the sweep then
# lets the Python loader decide. Throws when the plain key carries anything but true/false.
# Pinned by tests/Test-ExecutorRecoverGate.ps1 and
# tests/test_executor_pool_config.py::test_executor_recover_reads_like_the_sweep.
function Get-ExecutorRecoverSetting {
    param([string]$ConfigPath)
    if (-not $ConfigPath -or -not (Test-Path -LiteralPath $ConfigPath)) { return 'off' }
    $state = @{ ml = $null }
    $section = ''
    $result = 'off'
    $ambiguous = $false
    foreach ($line in [System.IO.File]::ReadAllLines($ConfigPath)) {
        $r = ConvertTo-TomlLineCode -Line $line -State $state
        $code = $r.code
        if (-not $code.Trim()) { continue }
        if ($r.eq -lt 0 -and $code -match '^\s*\[\[?(?<h>.*?)\]\]?\s*$') {
            $h = $Matches.h
            if ($h -match '["''\\]') { $section = '?' } else { $section = ($h -replace '\s*\.\s*', '.').Trim() }
            continue
        }
        if ($r.eq -lt 0) {
            if ($code -match 'executor_recover') { $ambiguous = $true }
            continue
        }
        $key = $code.Substring(0, $r.eq).Trim()
        $value = $code.Substring($r.eq + 1).Trim()
        $relevant = $section -in @('', 'executor_pool', '?')
        if ($value -match 'executor_recover') { $ambiguous = $true; continue }
        if ($section -eq 'executor_pool' -and $key -ceq 'executor_recover') {
            if ($value -ceq 'true') { $result = 'on' }
            elseif ($value -ceq 'false') { $result = 'off' }
            else { throw "[executor_pool].executor_recover in $ConfigPath is not the literal true or false; fix the config by hand." }
            continue
        }
        if (-not $relevant) { continue }
        if ($key -match '["''\\]') { $ambiguous = $true; continue }
        if ($section -eq '' -and ($key -replace '\s*\.\s*', '.') -match '^executor_pool(\.|$)') { $ambiguous = $true; continue }
        if ($section -eq '?' -and $key -match 'executor_recover') { $ambiguous = $true; continue }
    }
    if ($ambiguous) { return 'ambiguous' }
    return $result
}

# One tick's executor-recover gate. Off: the CLI is not run and the launch is allowed (Called=$false).
# On, or an unreadable setting: anything but a clean exit 0 stops the launch. $Invoke is
# { param($arguments, $timeoutSeconds, $label) } returning Invoke-BoundedUvProbe's result shape.
function Invoke-ExecutorRecoverGate {
    param(
        [string]$ConfigPath,
        [Parameter(Mandatory)][string]$StateDir,
        [int]$TimeoutSeconds = 60,
        [Parameter(Mandatory)][scriptblock]$Invoke
    )
    try { $setting = Get-ExecutorRecoverSetting -ConfigPath $ConfigPath }
    catch {
        return [pscustomobject]@{ Allowed = $false; Reason = 'config-unreadable'; Called = $false
            LogLine = 'executor-recover-stop reason=config-unreadable' }
    }
    if ($setting -eq 'off') { return [pscustomobject]@{ Allowed = $true; Reason = $null; Called = $false; LogLine = $null } }
    $cliArgs = @('-m', 'spirrow_mindwire.cli', 'executor-recover', '--state-dir', $StateDir)
    if ($ConfigPath) { $cliArgs += @('--config', $ConfigPath) }
    $r = & $Invoke $cliArgs $TimeoutSeconds 'executor-recover'
    if ($null -eq $r -or $r.timedOut -or $r.error -or $null -eq $r.code) {
        return [pscustomobject]@{ Allowed = $false; Reason = 'probe-failed'; Called = $true
            LogLine = 'executor-recover-stop reason=probe-failed' }
    }
    $out = @("$($r.stdout)" -split "`r?`n")
    # 'ambiguous' defers to the Python loader: its not_configured is then the answer, not a mismatch.
    if ([int]$r.code -eq 0 -and ($out -match 'not_configured')) {
        if ($setting -eq 'ambiguous') { return [pscustomobject]@{ Allowed = $true; Reason = $null; Called = $true; LogLine = $null } }
        return [pscustomobject]@{ Allowed = $false; Reason = 'config-mismatch'; Called = $true
            LogLine = 'executor-recover-stop reason=config-mismatch' }
    }
    $v = Get-ExecutorRecoverVerdict -ExitCode ([int]$r.code) -Output $out
    $v | Add-Member -NotePropertyName Called -NotePropertyValue $true
    return $v
}
