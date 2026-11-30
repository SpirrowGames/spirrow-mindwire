# Stall ledger digest wiring (T-stalled-pr-has-no-detector D-16d-2; Bohr msg-10259 Obj-8-2 / Obj-8-3).
#
# What this file pins:
#   * a delivered message is acked with exactly the render's `posted` list
#   * a failed or skipped send acks nothing (the same records come back next digest)
#   * a degraded render sends New-DegradedDigestMessage and acks nothing
#   * a render that fails (probe error, non-zero exit, no JSON) still sends one visible line, no ack
#   * an ack that fails is logged; nothing throws
#   * wiring: the wrapper dot-sources the lib and calls it with $DigestBudget after the digest is
#     delivered, through Send-Notification
#
# Repo convention: plain pwsh with a Check helper, not Pester.

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $repoRoot 'deploy/lib/StallDigest.ps1')

$script:failures = 0
function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = '')
    if ($Condition) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}

$script:logs = @()
function Write-Log { param([string]$Message) $script:logs += $Message }
function Get-ProbeJsonLine { param($Result) if (-not $Result.stdout) { return $null }; return ($Result.stdout -split "`r?`n" | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1) }
function New-DegradedDigestMessage { param([int]$WaitingCount, [string]$CurrentPeriod) return "DEGRADED $WaitingCount $CurrentPeriod" }

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("stall-digest-test-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
$script:ackFiles = @()
function New-ProbeInputFile {
    param([string]$Json, [string]$Label)
    $p = Join-Path $tmp ("in-" + [guid]::NewGuid() + ".json")
    [System.IO.File]::WriteAllText($p, $Json)
    return $p
}
function Remove-ProbeInputFile { param([string]$Path) if ($Path -and (Test-Path -LiteralPath $Path)) { Remove-Item -LiteralPath $Path } }

$posted2 = '[{"key":"thread:p/T-a","epoch":"2026-11-01T00:00:00+00:00","kind":"first","milestone":0},{"key":"thread:p/T-b","epoch":"2026-11-02T00:00:00+00:00","kind":"milestone","milestone":2}]'
$posted1 = '[{"key":"thread:p/T-a","epoch":"2026-11-01T00:00:00+00:00","kind":"first","milestone":0}]'
function New-Render { param([string]$Posted, [bool]$Degraded = $false)
    $d = if ($Degraded) { 'true' } else { 'false' }
    $text = if ($Degraded) { 'null' } else { '"MindWire stall ledger\nA p/T-a 29d"' }
    return "{`"kind`":`"stall_digest`",`"degraded`":$d,`"text`":$text,`"open_total`":7,`"posted`":$Posted}"
}

# One fake probe for every case; New-Fake sets what it answers. Not a closure: a closure's
# $script: is its own module scope, so the recorded calls would not be visible here.
$script:fake = @{}
$script:FakeInvoke = {
    param($a, $t, $l)
    $script:calls += , @{ args = @($a); label = $l }
    if ($l -eq 'stall-digest-render') {
        return @{ ok = $script:fake.RenderOk; code = $script:fake.RenderCode; stdout = $script:fake.RenderStdout; stderr = ''; error = 'boom' }
    }
    $script:ackFiles += , (Get-Content -Raw -LiteralPath $a[-1])
    return @{ ok = $true; code = $script:fake.AckCode; stdout = '{"kind":"stall_digest_ack","applied":2}'; stderr = '' }
}
function New-Fake {
    param([string]$RenderStdout, [int]$RenderCode = 0, [bool]$RenderOk = $true, [int]$AckCode = 0)
    $script:calls = @()
    $script:sent = @()
    $script:fake = @{ RenderStdout = $RenderStdout; RenderCode = $RenderCode; RenderOk = $RenderOk; AckCode = $AckCode }
    return @{ Invoke = $script:FakeInvoke }
}

try {
    $common = @{ ScriptPath = 'scripts/stall_ledger_tick.py'; DataDir = 'D:\data'; Budget = 1950; CurrentPeriod = '2026-11-30' }
    $sendOk = { param($m) $script:sent += $m; return @{ status = 'sent'; class = 'ok' } }
    $sendFail = { param($m) $script:sent += $m; return @{ status = 'failed'; class = 'transient' } }
    $sendSkip = { param($m) $script:sent += $m; return @{ status = 'skipped'; class = 'no-webhook' } }

    # delivered -> ack with exactly the posted list
    $script:ackFiles = @()
    $f = New-Fake -RenderStdout (New-Render $posted2)
    $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendOk
    Check 'delivered: render then ack' ($script:calls.Count -eq 2 -and $script:calls[0].label -eq 'stall-digest-render' -and $script:calls[1].label -eq 'stall-digest-ack')
    Check 'render gets the budget' (($script:calls[0].args -join ' ') -like '*--digest-render --budget 1950*')
    Check 'render gets the data dir' (($script:calls[0].args -join ' ') -like '*--data-dir D:\data*')
    Check 'the text is what is sent' ($script:sent.Count -eq 1 -and $script:sent[0] -like 'MindWire stall ledger*A p/T-a 29d')
    $acked = if ($script:ackFiles.Count -eq 1) { ($script:ackFiles[0] | ConvertFrom-Json).posted } else { @() }
    Check 'ack carries exactly the posted entries' (@($acked).Count -eq 2 -and $acked[0].key -eq 'thread:p/T-a' -and $acked[1].kind -eq 'milestone' -and $acked[1].milestone -eq 2)
    Check 'outcome acked' ($o.acked -eq $true -and $o.posted -eq 2)
    Check 'ack input file removed' (@(Get-ChildItem -LiteralPath $tmp -Filter 'in-*').Count -eq 0)

    # a single posted entry stays a list
    $script:ackFiles = @()
    $f = New-Fake -RenderStdout (New-Render $posted1)
    $null = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendOk
    Check 'one entry is still a list' ($script:ackFiles.Count -eq 1 -and $script:ackFiles[0] -like '*"posted":`[*')

    # failed send -> no ack
    $f = New-Fake -RenderStdout (New-Render $posted2)
    $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendFail
    Check 'failed send: no ack' ($script:calls.Count -eq 1 -and -not $o.acked -and $o.reason -eq 'not-delivered')

    # skipped (no webhook) -> no ack
    $f = New-Fake -RenderStdout (New-Render $posted2)
    $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendSkip
    Check 'skipped send: no ack' ($script:calls.Count -eq 1 -and -not $o.acked)

    # degraded -> New-DegradedDigestMessage, no ack
    $f = New-Fake -RenderStdout (New-Render '[]' -Degraded $true)
    $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendOk
    Check 'degraded: the fixed degraded message' ($script:sent.Count -eq 1 -and $script:sent[0] -eq 'DEGRADED 7 2026-11-30')
    Check 'degraded: no ack' ($script:calls.Count -eq 1 -and -not $o.acked -and $o.reason -eq 'degraded')

    # render failures -> one visible line, no ack
    foreach ($case in @(
            @{ name = 'probe error'; ok = $false; code = 0; out = '' },
            @{ name = 'non-zero exit'; ok = $true; code = 2; out = (New-Render $posted2) },
            @{ name = 'no JSON'; ok = $true; code = 0; out = 'garbage' })) {
        $f = New-Fake -RenderStdout $case.out -RenderOk $case.ok -RenderCode $case.code
        $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendOk
        Check "render $($case.name): one failure line sent" ($script:sent.Count -eq 1 -and $script:sent[0] -like 'MindWire stall ledger*描画に失敗*')
        Check "render $($case.name): no ack" ($script:calls.Count -eq 1 -and -not $o.acked -and $o.reason -eq 'render-failed')
    }

    # ack fails -> logged, not thrown
    $script:logs = @()
    $f = New-Fake -RenderStdout (New-Render $posted2) -AckCode 3
    $o = Send-StallLedgerDigest @common -Invoke $f.Invoke -Send $sendOk
    Check 'ack failure: reported' (-not $o.acked -and $o.reason -eq 'ack-failed' -and ($script:logs -join "`n") -like '*ack failed*')

    # a throwing sender never escapes
    $o = Send-StallLedgerDigest @common -Invoke (New-Fake -RenderStdout (New-Render $posted2)).Invoke -Send { param($m) throw 'webhook exploded' }
    Check 'a throw is caught' ($o.reason -eq 'error')

    # wiring
    $sweep = Get-Content -Raw -LiteralPath (Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1')
    Check 'wrapper dot-sources the lib' ($sweep -match "\. \(Join-Path \`$PSScriptRoot 'lib/StallDigest\.ps1'\)")
    Check 'wrapper calls it with the digest budget' ($sweep -match 'Send-StallLedgerDigest[^\n]*`\s*\n\s*-DataDir \$dataDir -Budget \$DigestBudget')
    Check 'wrapper sends through Send-Notification' ($sweep -match "-Send \{ param\(\`$m\) Send-Notification -Message \`$m \}")
    Check 'wrapper calls it only once the digest is delivered' ($sweep -match '(?s)if \(Test-DigestDelivered -Result \$result\) \{\s*\$null = Send-StallLedgerDigest')
}
finally {
    Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue
}

if ($script:failures -gt 0) { Write-Host "$($script:failures) check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
