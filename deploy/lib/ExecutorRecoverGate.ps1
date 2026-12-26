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
# deploy/run-conductor-scheduled.ps1 calls Invoke-ExecutorRecoverGate once per tick, before its
# candidate loop, and skips every candidate when the verdict's Allowed is false.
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

# Index just past the closing delimiter $Q3 of a multi-line string, searching from $From, or -1.
# In a basic string ("""), a backslash escapes the next character, so \""" does not close it
# (PR #761 gate round 2, objection 2); up to two quotes directly before the delimiter belong to
# the string, as TOML allows.
function Find-TomlMlClose {
    param([string]$Line, [int]$From, [string]$Q3)
    $q = $Q3[0]
    $i = $From
    while ($i -lt $Line.Length) {
        if ($q -eq '"' -and $Line[$i] -eq '\') { $i += 2; continue }
        if ($i + 3 -le $Line.Length -and $Line.Substring($i, 3) -eq $Q3) {
            $j = $i + 3
            $extra = 0
            while ($extra -lt 2 -and $j -lt $Line.Length -and $Line[$j] -eq $q) { $j++; $extra++ }
            return $j
        }
        $i++
    }
    return -1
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
        $end = Find-TomlMlClose -Line $Line -From 0 -Q3 $State.ml
        if ($end -lt 0) { return @{ code = ''; eq = -1 } }
        $i = $end
        $State.ml = $null
        $null = $sb.Append('S')
    }
    while ($i -lt $n) {
        $c = $Line[$i]
        if ($c -eq '#') { break }
        if ($c -eq '"' -or $c -eq "'") {
            $q3 = ([string]$c) * 3
            if ($i + 3 -le $n -and $Line.Substring($i, 3) -eq $q3) {
                $end = Find-TomlMlClose -Line $Line -From ($i + 3) -Q3 $q3
                $null = $sb.Append('S')
                if ($end -lt 0) { $State.ml = $q3; break }
                $i = $end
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

# A TOML key (dotted, bare / "basic" with escapes decoded / 'literal' segments) as a string array,
# or $null when it does not parse (PR #761 gate round 2, objection 3: decode the key exactly, so
# only a key that can name the setting is uncertain).
function ConvertFrom-TomlKey {
    param([string]$Text)
    $segs = [System.Collections.Generic.List[string]]::new()
    $i = 0
    $n = $Text.Length
    while ($true) {
        while ($i -lt $n -and $Text[$i] -match '[ \t]') { $i++ }
        if ($i -ge $n) { return $null }
        $c = $Text[$i]
        if ($c -eq '"') {
            $sb = [System.Text.StringBuilder]::new()
            $i++
            $closed = $false
            while ($i -lt $n) {
                $d = $Text[$i]
                if ($d -eq '"') { $closed = $true; $i++; break }
                if ($d -eq '\') {
                    if ($i + 1 -ge $n) { return $null }
                    $e = $Text[$i + 1]
                    switch -CaseSensitive ($e) {
                        'b' { $null = $sb.Append([char]8); $i += 2 }
                        't' { $null = $sb.Append("`t"); $i += 2 }
                        'n' { $null = $sb.Append("`n"); $i += 2 }
                        'f' { $null = $sb.Append([char]12); $i += 2 }
                        'r' { $null = $sb.Append("`r"); $i += 2 }
                        '"' { $null = $sb.Append('"'); $i += 2 }
                        '\' { $null = $sb.Append('\'); $i += 2 }
                        'u' {
                            if ($i + 6 -gt $n -or $Text.Substring($i + 2, 4) -notmatch '^[0-9A-Fa-f]{4}$') { return $null }
                            $null = $sb.Append([char]::ConvertFromUtf32([Convert]::ToInt32($Text.Substring($i + 2, 4), 16))); $i += 6
                        }
                        'U' {
                            if ($i + 10 -gt $n -or $Text.Substring($i + 2, 8) -notmatch '^[0-9A-Fa-f]{8}$') { return $null }
                            $null = $sb.Append([char]::ConvertFromUtf32([Convert]::ToInt32($Text.Substring($i + 2, 8), 16))); $i += 10
                        }
                        default { return $null }
                    }
                    continue
                }
                $null = $sb.Append($d)
                $i++
            }
            if (-not $closed) { return $null }
            $segs.Add($sb.ToString())
        }
        elseif ($c -eq "'") {
            $end = $Text.IndexOf("'", $i + 1)
            if ($end -lt 0) { return $null }
            $segs.Add($Text.Substring($i + 1, $end - $i - 1))
            $i = $end + 1
        }
        else {
            $m = [regex]::Match($Text.Substring($i), '^[A-Za-z0-9_-]+')
            if (-not $m.Success) { return $null }
            $segs.Add($m.Value)
            $i += $m.Length
        }
        while ($i -lt $n -and $Text[$i] -match '[ \t]') { $i++ }
        if ($i -ge $n) { return , $segs.ToArray() }
        if ($Text[$i] -ne '.') { return $null }
        $i++
    }
}

# The executor_recover member of a simple inline table `{ k = v, ... }`: its raw value, '' when the
# table has no such member, or $null when the table is not simple (a quote, a nested table or
# array, or a member that is not `bare-key = value`) and so is left to the Python loader.
function Read-TomlSimpleInlineRecover {
    param([string]$Value)
    # $Value is the raw text after `=` (string values are masked in the code view, so a quoted key
    # there would look bare). With no quote in it, a `#` can only start the trailing comment.
    if ($Value -match '["'']') { return $null }
    $hash = $Value.IndexOf('#')
    if ($hash -ge 0) { $Value = $Value.Substring(0, $hash) }
    $Value = $Value.Trim()
    if ($Value -notmatch '^\{(?<body>[^{}\[\]]*)\}$') { return $null }
    $body = $Matches.body
    if (-not $body.Trim()) { return '' }
    $found = ''
    foreach ($member in $body.Split(',')) {
        if ($member -notmatch '^\s*(?<k>[A-Za-z0-9_-]+)\s*=\s*(?<v>\S+)\s*$') { return $null }
        if ($Matches.k -ceq 'executor_recover') { $found = $Matches.v }
    }
    return $found
}

# [executor_pool].executor_recover from the mindwire.toml at $ConfigPath: 'on', 'off', or
# 'ambiguous'. Comments and string values never count (PR-gate round 1, obj 3); keys and table
# headers are decoded exactly (quotes, escapes, dots), so a quoted or escaped spelling of the
# setting is read like the plain one and an unrelated quoted key changes nothing (round 1 obj 2,
# round 2 obj 3). 'ambiguous' — the sweep then lets the Python loader decide — only for what can
# still define the setting without being decoded here: an `executor_pool` inline table that is not
# simple (see Read-TomlSimpleInlineRecover; round 3 obj 2), or a key
# or header that does not parse while it could be the setting. Throws when the setting carries
# anything but true/false. Pinned by tests/Test-ExecutorRecoverGate.ps1 and
# tests/test_executor_pool_config.py::test_executor_recover_reads_like_the_sweep.
function Get-ExecutorRecoverSetting {
    param([string]$ConfigPath)
    if (-not $ConfigPath -or -not (Test-Path -LiteralPath $ConfigPath)) { return 'off' }
    $state = @{ ml = $null }
    $section = @()
    $sectionKnown = $true
    $result = 'off'
    $ambiguous = $false
    foreach ($line in [System.IO.File]::ReadAllLines($ConfigPath)) {
        $r = ConvertTo-TomlLineCode -Line $line -State $state
        $code = $r.code
        if (-not $code.Trim()) { continue }
        if ($r.eq -lt 0 -and $code -match '^\s*\[\[?(?<h>.*?)\]\]?\s*$') {
            $h = ConvertFrom-TomlKey -Text $Matches.h
            if ($null -eq $h) { $section = @(); $sectionKnown = $false } else { $section = @($h); $sectionKnown = $true }
            continue
        }
        if ($r.eq -lt 0) { continue }
        $value = $code.Substring($r.eq + 1).Trim()
        $k = ConvertFrom-TomlKey -Text $code.Substring(0, $r.eq)
        if (-not $sectionKnown) {
            if ($null -eq $k -or ($k -join '.') -match 'executor_recover|executor_pool') { $ambiguous = $true }
            continue
        }
        if ($null -eq $k) {
            if ($section.Count -eq 0 -or ($section.Count -eq 1 -and $section[0] -ceq 'executor_pool')) { $ambiguous = $true }
            continue
        }
        $full = @($section) + @($k)
        if ($full.Count -eq 2 -and $full[0] -ceq 'executor_pool' -and $full[1] -ceq 'executor_recover') {
            if ($value -ceq 'true') { $result = 'on' }
            elseif ($value -ceq 'false') { $result = 'off' }
            else { throw "[executor_pool].executor_recover in $ConfigPath is not the literal true or false; fix the config by hand." }
            continue
        }
        if ($full.Count -eq 1 -and $full[0] -ceq 'executor_pool') {
            # An inline table (PR #761 gate round 3, objection 2): a simple one — bare keys and
            # quote-free scalar values only — is decoded here, so `{}` and an explicit false stay
            # off without the CLI; anything else defers to the Python loader.
            $inline = Read-TomlSimpleInlineRecover -Value $line.Substring($line.IndexOf('=') + 1)
            if ($null -eq $inline) { $ambiguous = $true; continue }
            if ($inline -ceq 'true') { $result = 'on' }
            elseif ($inline -ceq 'false' -or $inline -ceq '') { $result = 'off' }
            else { throw "[executor_pool].executor_recover in $ConfigPath is not the literal true or false; fix the config by hand." }
        }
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
