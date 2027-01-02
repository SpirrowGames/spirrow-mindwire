# Wiring test for the attach tick (T-naysayer-reads-the-repo-read-only PR 1c, msg-15797, msg-15982).
#
# Invoke-AttachTickStep in deploy/run-conductor-scheduled.ps1: the tick summary is logged; a notice
# is sent, and mark-notified runs only when the send returned 'sent' (a failed send is left for the
# next tick); a failed tick or a throwing seam is one log line and never throws; the step is called
# once in the sweep body, after the refer-back tick. The CLI seams are stubbed, so uv never runs;
# the argv is pinned by tests/test_bounded_probe_cli_contract.py and the Python side by
# tests/test_naysayer_attach_tick.py. Same lift-from-AST pattern as Test-BoundedProbe.ps1.

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1'
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw 'deploy/run-conductor-scheduled.ps1 does not parse' }
$functions = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
$fn = $functions | Where-Object { $_.Name -eq 'Invoke-AttachTickStep' } | Select-Object -First 1
if (-not $fn) { throw 'function not found in sweep script: Invoke-AttachTickStep' }
Invoke-Expression $fn.Extent.Text
foreach ($name in @('ConvertFrom-AttachTickProbe', 'Get-ProbeJsonLine')) {
    $f = $functions | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $f) { throw "function not found in sweep script: $name" }
    Invoke-Expression $f.Extent.Text
}

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host "  PASS  $Name" }
    else { Write-Host "  FAIL  $Name — expected [$Expected], got [$Actual]"; $script:failures++ }
}
function CheckTrue { param([string]$Name, [bool]$Cond) Check $Name $true $Cond }

$script:logLines = [System.Collections.Generic.List[string]]::new()
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }
function Confirm-LogWorthKeeping { }
function ConvertTo-SingleLogLine { param([string]$Text) return ($Text -replace "[`r`n]+", ' ') }

$script:tickReturn = $null
$script:tickThrow = $false
$script:sendStatus = 'sent'
$script:sent = [System.Collections.Generic.List[string]]::new()
$script:marked = [System.Collections.Generic.List[string]]::new()
function Invoke-AttachTickCli {
    if ($script:tickThrow) { throw [System.IO.IOException]::new('secret detail') }
    return $script:tickReturn
}
$script:markReturn = $null
function Invoke-AttachMarkNotifiedCli {
    param([string]$Activation)
    $script:marked.Add($Activation)
    if ($null -ne $script:markReturn) { return $script:markReturn }
    return @{ ok = $true; exitCode = 0; summary = [pscustomobject]@{ result = 'ok' } }
}
function Send-Notification {
    param([string]$Message)
    $script:sent.Add($Message)
    return @{ status = $script:sendStatus }
}
function Reset-Stubs { $script:logLines.Clear(); $script:sent.Clear(); $script:marked.Clear() }
function Summary {
    param($Notice)
    return @{ ok = $true; exitCode = 0; summary = [pscustomobject]@{
        result = 'ok'; attach_enabled = $true; source = 'file'; activation = '2027-01-01T00:00:00+00:00'
        crossed_at = $null; notified = $false; notice = $Notice } }
}

Write-Host 'No notice: summary logged, nothing sent'
Reset-Stubs
$script:tickReturn = Summary $null
Invoke-AttachTickStep
Check 'no notice: nothing sent' 0 $script:sent.Count
CheckTrue 'no notice: summary logged' (($script:logLines -match '^attach tick: enabled=True source=file').Count -eq 1)

Write-Host 'Notice sent: mark-notified runs for that activation'
Reset-Stubs
$script:sendStatus = 'sent'
$script:tickReturn = Summary 'attach report due — x'
Invoke-AttachTickStep
Check 'sent: one notice' 1 $script:sent.Count
Check 'sent: marked once' 1 $script:marked.Count
Check 'sent: marked activation' '2027-01-01T00:00:00+00:00' $script:marked[0]

CheckTrue 'sent: marked logged ok' (($script:logLines -match 'mark-notified result=ok$').Count -eq 1)

Write-Host 'Notice sent, marking failed: exit code and class logged (round 1 advisory 8)'
Reset-Stubs
$script:markReturn = @{ ok = $false; exitCode = 1; summary = [pscustomobject]@{ result = 'error'; error_class = 'OSError' } }
Invoke-AttachTickStep
$script:markReturn = $null
CheckTrue 'mark failed: logged with exit and class' (($script:logLines -match 'mark-notified FAILED exit=1 result=error error=OSError; delivery acknowledgment unconfirmed').Count -eq 1)

Write-Host 'Real converter: fractional activation kept verbatim (round 2 Obj-2-3)'
Reset-Stubs
$script:sendStatus = 'sent'
$act = '2027-01-01T00:00:00.123456+00:00'
$stdout = 'noise' + "`n" + ('{"activation": "' + $act + '", "attach_enabled": true, "crossed_at": "2027-01-15T00:00:00.654321+00:00", "crossed_by": "deadline", "latest_activation": "' + $act + '", "notice": "attach report due - x", "notified": false, "result": "ok", "source": "file"}')
$script:tickReturn = ConvertFrom-AttachTickProbe -Probe @{ ok = $true; code = 0; stdout = $stdout }
Check 'real converter: activation is a string' 'String' $script:tickReturn.summary.activation.GetType().Name
Invoke-AttachTickStep
Check 'real converter: marked once' 1 $script:marked.Count
Check 'real converter: fractional activation kept verbatim' $act $script:marked[0]
Check 'real converter: crossed_at verbatim' '2027-01-15T00:00:00.654321+00:00' $script:tickReturn.summary.crossed_at

Write-Host 'Notice failed: not marked, retried next tick'
Reset-Stubs
$script:sendStatus = 'failed'
Invoke-AttachTickStep
Check 'failed: send attempted' 1 $script:sent.Count
Check 'failed: not marked' 0 $script:marked.Count
CheckTrue 'failed: logged as retried' (($script:logLines -match 'notice not sent \(status=failed\); retried next tick').Count -eq 1)
$script:sendStatus = 'skipped'
Reset-Stubs
Invoke-AttachTickStep
Check 'skipped (no webhook): not marked' 0 $script:marked.Count

Write-Host 'Failures never throw'
Reset-Stubs
$script:tickReturn = @{ ok = $false; exitCode = 1; summary = [pscustomobject]@{ result = 'error'; error_class = 'RuntimeError' } }
$threw = $false
try { Invoke-AttachTickStep } catch { $threw = $true }
CheckTrue 'error summary: no throw' (-not $threw)
CheckTrue 'error summary: logged by class' (($script:logLines -match 'attach tick: exit=1 result=error error=RuntimeError').Count -eq 1)
Check 'error summary: nothing sent' 0 $script:sent.Count
Reset-Stubs
$script:tickThrow = $true
$threw = $false
try { Invoke-AttachTickStep } catch { $threw = $true }
$script:tickThrow = $false
CheckTrue 'throwing seam: no throw' (-not $threw)
CheckTrue 'throwing seam: class only, no message' ((($script:logLines -match 'FAILED \(wrapper error\) IOException').Count -eq 1) -and -not ($script:logLines -match 'secret detail').Count)

Write-Host 'Call site: once, after the refer-back tick'
$calls = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-AttachTickStep' }, $true))
Check 'call site: exactly one' 1 $calls.Count
$refer = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-ReferBackTickStep' }, $true))
CheckTrue 'call site: after the refer-back tick' ($calls.Count -eq 1 -and $refer.Count -ge 1 -and $calls[0].Extent.StartOffset -gt $refer[-1].Extent.StartOffset)

Write-Host ''
if ($script:failures -gt 0) {
    Write-Host "FAILED: $($script:failures) check(s)"
    exit 1
}
Write-Host 'All attach-tick wiring checks passed.'
exit 0
