# Pins deploy/lib/ExecutorRecoverSetting.ps1 (ADR-2026-10-09-23 4c-3b): how the sweep reads
# [executor_pool].executor_recover without the CLI — 'on', 'off' or 'ambiguous', and a throw for
# any value but the literals true / false.
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/ExecutorRecoverSetting.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("ers-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
    $cfg = Join-Path $tmp 'mindwire.toml'
    Check 'no config file reads off' ((Get-ExecutorRecoverSetting -ConfigPath $cfg) -eq 'off')
    foreach ($case in @(
            @{ n = 'no key'; body = "[executor_pool]`nmagickit_url = `"http://x`"`n"; want = 'off' },
            @{ n = 'key false'; body = "[executor_pool]`nexecutor_recover = false # off`n"; want = 'off' },
            @{ n = 'key true'; body = "[executor_pool]`nexecutor_recover = true`n"; want = 'on' },
            @{ n = 'comment names the key'; body = "schema_version = 1 # executor_recover = true`n"; want = 'off' },
            @{ n = 'string value names the key'; body = "[executor_pool]`nnote = `"executor_recover = true`"`n"; want = 'off' },
            @{ n = 'multi-line string names the key'; body = "[executor_pool]`nnote = `"`"`"`nexecutor_recover = true`n`"`"`"`n"; want = 'off' },
            @{ n = 'multi-line literal string names the key'; body = "[executor_pool]`nnote = '''`nexecutor_recover = true`n'''`n"; want = 'off' },
            @{ n = 'multi-line array with nested [1] then enabled'; body = "[executor_pool]`nmatrix = [`n    [1]`n]`nexecutor_recover = true`n"; want = 'on' },
            @{ n = 'multi-line array with string brackets then enabled'; body = "[executor_pool]`nmatrix = [`n    `"]`", `"[x]`",`n    [1, 2],`n]`nexecutor_recover = true`n"; want = 'on' },
            @{ n = 'multi-line array with quoted ] before nested [1] then enabled'; body = "[executor_pool]`nmatrix = [`n    `"]`",`n    [1]`n]`nexecutor_recover = true`n"; want = 'on' },
            @{ n = 'inline false + quote in comment'; body = "executor_pool = { executor_recover = false } # don't enable recovery`n"; want = 'off' },
            @{ n = 'escaped triple quote then enabled'; body = "projects = [`"`"`"a\`"`"`"b`"`"`"]`n[executor_pool]`nexecutor_recover = true`n"; want = 'on' },
            @{ n = 'key in another table'; body = "[executors.x]`nexecutor_recover = true`n"; want = 'off' },
            @{ n = 'quoted key'; body = "[executor_pool]`n`"executor_recover`" = true`n"; want = 'on' },
            @{ n = 'escaped key'; body = "[executor_pool]`n`"executor\u005frecover`" = true`n"; want = 'on' },
            @{ n = 'dotted key'; body = "executor_pool.executor_recover = true`n"; want = 'on' },
            @{ n = 'unrelated quoted key + false'; body = "`"schema_version`" = 1`n[executor_pool]`nexecutor_recover = false`n"; want = 'off' },
            @{ n = 'inline false'; body = "executor_pool = { executor_recover = false }`n"; want = 'off' },
            @{ n = 'inline empty'; body = "executor_pool = {} # empty`n"; want = 'off' },
            @{ n = 'inline true'; body = "executor_pool = { executor_recover = true }`n"; want = 'on' },
            # PR #761 gate round 4, objection 4: quoted member keys and string values are decoded.
            @{ n = 'inline quoted key'; body = "executor_pool = { `"executor_recover`" = true }`n"; want = 'on' },
            @{ n = 'inline escaped quoted key + false'; body = "executor_pool = { 'a' = 1, `"executor\u005frecover`" = false }`n"; want = 'off' },
            # PR #775 gate round 1, objection 4: the true counterpart tells recognition from absence.
            @{ n = 'inline escaped quoted key + true'; body = "executor_pool = { 'a' = 1, `"executor\u005frecover`" = true }`n"; want = 'on' },
            # Objection 2: an escaped NUL makes a different key; ordinal comparison keeps it apart.
            @{ n = 'escaped NUL in inline key is another key'; body = "executor_pool = { `"executor\u0000_recover`" = true }`n"; want = 'off' },
            @{ n = 'escaped NUL in key is another key'; body = "[executor_pool]`n`"executor\u0000_recover`" = true`n"; want = 'off' },
            @{ n = 'escaped NUL in header is another table'; body = "[`"executor\u0000_pool`"]`nexecutor_recover = true`n"; want = 'off' },
            # Objection 1: a date-time with a space separator is a scalar, not a parse failure.
            @{ n = 'inline date-time with space + false'; body = "executor_pool = { stamp = 1979-05-27 07:32:00, executor_recover = false }`n"; want = 'off' },
            @{ n = 'inline date-time with space + true'; body = "executor_pool = { stamp = 1979-05-27 07:32:00Z, executor_recover = true }`n"; want = 'on' },
            @{ n = 'inline quoted value + true'; body = "executor_pool = { magickit_url = `"http://x`", executor_recover = true }`n"; want = 'on' },
            @{ n = 'inline quoted value + false'; body = "executor_pool = { magickit_url = `"http://x`", executor_recover = false }`n"; want = 'off' },
            @{ n = 'inline quoted value, recover absent'; body = "executor_pool = { magickit_url = `"http://x`" } # don't`n"; want = 'off' },
            @{ n = 'inline string holding the key, a comma and a brace'; body = "executor_pool = { note = `"executor_recover = true, }\`"`", x = 'y,}' }`n"; want = 'off' },
            @{ n = 'inline nested value'; body = "executor_pool = { a = { b = 1 }, executor_recover = false }`n"; want = 'ambiguous' })) {
        Set-Content -LiteralPath $cfg -Value $case.body -NoNewline
        $got = Get-ExecutorRecoverSetting -ConfigPath $cfg
        Check "$($case.n) reads $($case.want)" ($got -eq $case.want) "got=$got"
    }
    foreach ($bad in @(
            "[executor_pool]`nexecutor_recover = `"true`"`n",
            "[executor_pool]`nexecutor_recover = True`n",
            "executor_pool = { executor_recover = 1 }`n",
            "executor_pool = { magickit_url = `"http://x`", executor_recover = `"false`" }`n",
            "executor_pool = { executor_recover.enabled = true }`n",
            "[executor_pool.executor_recover]`nenabled = true`n",
            "executor_pool.executor_recover.enabled = true`n",
            "[executor_pool]`nexecutor_recover.enabled = true`n")) {
        Set-Content -LiteralPath $cfg -Value $bad -NoNewline
        $threw = $false
        try { $null = Get-ExecutorRecoverSetting -ConfigPath $cfg } catch { $threw = $true }
        Check "non-literal value throws: $($bad.Trim() -replace "`n", ' / ')" $threw
    }
}
finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }

if ($script:failures -gt 0) { Write-Host "FAILED: $($script:failures)"; exit 1 }
Write-Host "Test-ExecutorRecoverSetting: all passed"
