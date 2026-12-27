# deploy/lib/ExecutorRecoverSetting.ps1 — the sweep's own reading of
# [executor_pool].executor_recover from mindwire.toml (ADR-2026-10-09-23 unit 4c-3b; split out of
# deploy/lib/ExecutorRecoverGate.ps1 for size, PR #761 gate round 3).
#
# Get-ExecutorRecoverSetting answers 'on', 'off' or 'ambiguous' without running the CLI, so a broken
# CLI cannot stop launches on a host where the setting is off (INV-0, thread msg-13988). Only the
# TOML literals true / false are accepted; any other value of the setting throws. Pinned by
# tests/Test-ExecutorRecoverSetting.ps1 and tests/Test-ExecutorRecoverGate.ps1.

# Ordinal string equality. PowerShell's -ceq compares with the invariant culture, which ignores
# characters such as U+0000 that a TOML escape (\u0000) can put into a quoted key, so a key TOML and
# Python treat as distinct could match the setting (PR #775 gate round 1, objection 2). Pinned by
# tests/Test-ExecutorRecoverSetting.ps1 ('escaped NUL in key ...' cases).
function Test-TomlOrdinalEq {
    param([string]$A, [string]$B)
    return [string]::Equals($A, $B, [StringComparison]::Ordinal)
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
# lines; while $State.depth > 0 the line continues an array value, so every string on it is masked
# and no '=' counts. Returns @{ code; eq } where eq is the index of the first '=' outside strings,
# or -1.
function ConvertTo-TomlLineCode {
    param([string]$Line, [hashtable]$State)
    $sb = [System.Text.StringBuilder]::new()
    $eq = -1
    $mask = [bool]($State.depth -gt 0)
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
            if ($eq -lt 0 -and -not $mask) { $null = $sb.Append($Line.Substring($i, $stop - $i)) } else { $null = $sb.Append('S') }
            $i = $stop
            continue
        }
        if ($c -eq '=' -and $eq -lt 0 -and -not $mask) { $eq = $sb.Length }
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

# The executor_recover member of an inline table `{ k = v, ... }`: its raw value, '' when the
# table has no such member, or $null when the table's structure is not one this reader scans (a
# nested table or array value, a multi-line string, an unclosed string, a missing `=`, `,` or `}`,
# a trailing comma) and so is left to the Python loader. This is a structural scan, not TOML
# validation: string escapes are skipped without being checked and any non-empty bare token is
# taken as a scalar, so invalid TOML such as `"\q"` can still be read here (PR #775 gate round 1,
# objection 3); the Python loader still refuses such a file wherever it reads it. Member keys are decoded like any key (quoted, escaped, dotted), and quoted string values
# are skipped with their escapes, so a string member such as magickit_url does not defer the table
# (PR #761 gate round 4, objection 4). A dotted member under executor_recover is returned as
# '{table}', which the caller rejects. Pinned by tests/Test-ExecutorRecoverSetting.ps1 and
# tests/Test-ExecutorRecoverGate.ps1.
function Read-TomlSimpleInlineRecover {
    param([string]$Value)
    $n = $Value.Length
    $i = 0
    while ($i -lt $n -and $Value[$i] -match '[ \t]') { $i++ }
    if ($i -ge $n -or $Value[$i] -ne '{') { return $null }
    $i++
    $found = ''
    $first = $true
    while ($true) {
        while ($i -lt $n -and $Value[$i] -match '[ \t]') { $i++ }
        if ($i -ge $n) { return $null }
        if ($Value[$i] -eq '}') {
            if (-not $first) { return $null }  # `{ a = 1, }`: a trailing comma is not TOML
            $i++
            break
        }
        # The member key: up to the first '=' outside quotes.
        $k0 = $i
        while ($i -lt $n -and $Value[$i] -ne '=') {
            $c = $Value[$i]
            if ($c -eq '"') {
                $i++
                while ($i -lt $n -and $Value[$i] -ne '"') { if ($Value[$i] -eq '\') { $i++ }; $i++ }
            }
            elseif ($c -eq "'") {
                $i++
                while ($i -lt $n -and $Value[$i] -ne "'") { $i++ }
            }
            if ($i -ge $n) { return $null }
            $i++
        }
        if ($i -ge $n) { return $null }
        $key = ConvertFrom-TomlKey -Text $Value.Substring($k0, $i - $k0)
        if ($null -eq $key) { return $null }
        $i++
        while ($i -lt $n -and $Value[$i] -match '[ \t]') { $i++ }
        if ($i -ge $n) { return $null }
        # The member value: a one-line string, or a bare scalar; anything else defers.
        $v0 = $i
        $c = $Value[$i]
        if ($c -eq '"' -or $c -eq "'") {
            if ($i + 3 -le $n -and $Value.Substring($i, 3) -eq ([string]$c) * 3) { return $null }
            $i++
            while ($i -lt $n -and $Value[$i] -ne $c) {
                if ($c -eq '"' -and $Value[$i] -eq '\') { $i++ }
                $i++
            }
            if ($i -ge $n) { return $null }
            $i++
        }
        elseif ($c -eq '{' -or $c -eq '[') { return $null }
        else {
            while ($i -lt $n -and $Value[$i] -notmatch '[ \t,}#]') { $i++ }
            # TOML lets one space separate the date and the time of a date-time
            # (`1979-05-27 07:32:00`); take the time part too (PR #775 gate round 1, objection 1).
            if ($Value.Substring($v0, $i - $v0) -cmatch '^\d{4}-\d{2}-\d{2}$' -and
                $Value.Substring($i) -cmatch '^ \d{2}:') {
                $i++
                while ($i -lt $n -and $Value[$i] -notmatch '[ \t,}#]') { $i++ }
            }
        }
        $raw = $Value.Substring($v0, $i - $v0)
        if (-not $raw) { return $null }
        if ((Test-TomlOrdinalEq $key[0] 'executor_recover')) {
            if ($key.Count -eq 1) { $found = $raw } else { return '{table}' }
        }
        $first = $false
        while ($i -lt $n -and $Value[$i] -match '[ \t]') { $i++ }
        if ($i -ge $n) { return $null }
        if ($Value[$i] -eq ',') { $i++; continue }
        if ($Value[$i] -ne '}') { return $null }
        $i++
        break
    }
    $rest = $Value.Substring($i).Trim()
    if ($rest -and -not $rest.StartsWith('#')) { return $null }
    return $found
}

# [executor_pool].executor_recover from the mindwire.toml at $ConfigPath: 'on', 'off', or
# 'ambiguous'. Comments and string values never count (PR-gate round 1, obj 3); keys and table
# headers are decoded exactly (quotes, escapes, dots), so a quoted or escaped spelling of the
# setting is read like the plain one and an unrelated quoted key changes nothing (round 1 obj 2,
# round 2 obj 3). 'ambiguous' — the sweep then lets the Python loader decide — only for what can
# still define the setting without being decoded here: an `executor_pool` inline table with a
# nested or multi-line value (see Read-TomlSimpleInlineRecover; round 3 obj 2, round 4 obj 4), or a key
# or header that does not parse while it could be the setting. Throws when the setting carries
# anything but true/false, including a table defined below it by a header or a longer key. Pinned by tests/Test-ExecutorRecoverGate.ps1 and
# tests/test_executor_pool_config.py::test_executor_recover_reads_like_the_sweep.
function Get-ExecutorRecoverSetting {
    param([string]$ConfigPath)
    if (-not $ConfigPath -or -not (Test-Path -LiteralPath $ConfigPath)) { return 'off' }
    $state = @{ ml = $null; depth = 0 }
    $bad = "[executor_pool].executor_recover in $ConfigPath is not the literal true or false; fix the config by hand."
    $section = @()
    $sectionKnown = $true
    $result = 'off'
    $ambiguous = $false
    foreach ($line in [System.IO.File]::ReadAllLines($ConfigPath)) {
        $r = ConvertTo-TomlLineCode -Line $line -State $state
        $code = $r.code
        if ($state.depth -gt 0) {
            # The line continues a multi-line array value: never a header or an assignment, so a
            # nested `[1]` cannot change the table (PR #765 gate round 1, objection 1).
            $state.depth += ([regex]::Matches($code, '\[').Count - [regex]::Matches($code, '\]').Count)
            if ($state.depth -lt 0) { $state.depth = 0 }
            continue
        }
        if (-not $code.Trim()) { continue }
        if ($r.eq -lt 0 -and $code -match '^\s*\[\[?(?<h>.*?)\]\]?\s*$') {
            $h = ConvertFrom-TomlKey -Text $Matches.h
            if ($null -eq $h) { $section = @(); $sectionKnown = $false } else { $section = @($h); $sectionKnown = $true }
            # A header below the setting makes it a table (round 1, objection 3).
            if ($null -ne $h -and $h.Count -ge 2 -and (Test-TomlOrdinalEq $h[0] 'executor_pool') -and (Test-TomlOrdinalEq $h[1] 'executor_recover')) { throw $bad }
            continue
        }
        if ($r.eq -lt 0) { continue }
        $value = $code.Substring($r.eq + 1).Trim()
        # Strings are masked to S in $value, so only array brackets are counted here.
        $state.depth += ([regex]::Matches($value, '\[').Count - [regex]::Matches($value, '\]').Count)
        if ($state.depth -lt 0) { $state.depth = 0 }
        $k = ConvertFrom-TomlKey -Text $code.Substring(0, $r.eq)
        if (-not $sectionKnown) {
            if ($null -eq $k -or ($k -join '.') -match 'executor_recover|executor_pool') { $ambiguous = $true }
            continue
        }
        if ($null -eq $k) {
            if ($section.Count -eq 0 -or ($section.Count -eq 1 -and (Test-TomlOrdinalEq $section[0] 'executor_pool'))) { $ambiguous = $true }
            continue
        }
        $full = @($section) + @($k)
        # A longer key below the setting (executor_pool.executor_recover.x = ...) makes it a table
        # (round 1, objection 3).
        if ($full.Count -gt 2 -and (Test-TomlOrdinalEq $full[0] 'executor_pool') -and (Test-TomlOrdinalEq $full[1] 'executor_recover')) { throw $bad }
        if ($full.Count -eq 2 -and (Test-TomlOrdinalEq $full[0] 'executor_pool') -and (Test-TomlOrdinalEq $full[1] 'executor_recover')) {
            if ((Test-TomlOrdinalEq $value 'true')) { $result = 'on' }
            elseif ((Test-TomlOrdinalEq $value 'false')) { $result = 'off' }
            else { throw $bad }
            continue
        }
        if ($full.Count -eq 1 -and (Test-TomlOrdinalEq $full[0] 'executor_pool')) {
            # An inline table (PR #761 gate round 3 obj 2, round 4 obj 4): one with scalar and
            # one-line string members is decoded here, so `{}`, an absent member and an explicit
            # false stay off without the CLI; a nested value defers to the Python loader.
            $inline = Read-TomlSimpleInlineRecover -Value $line.Substring($line.IndexOf('=') + 1)
            if ($null -eq $inline) { $ambiguous = $true; continue }
            if ((Test-TomlOrdinalEq $inline 'true')) { $result = 'on' }
            elseif ((Test-TomlOrdinalEq $inline 'false') -or (Test-TomlOrdinalEq $inline '')) { $result = 'off' }
            else { throw $bad }
        }
    }
    if ($ambiguous) { return 'ambiguous' }
    return $result
}
