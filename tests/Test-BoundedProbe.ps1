# Regression guard for T-parked-humans-probe-has-no-timeout (final spec: Bohr msg-5414).
#
# On 2026-10-01 `$payload | & uv run python scripts/parked_humans.py` sat at 0 CPU / 0 TCP for 20+
# minutes with no upper bound, the wrapper never returned, and every project's conductor stopped
# for ~77 minutes. This file pins the fix in deploy/run-conductor-scheduled.ps1:
#
#   H  — Invoke-BoundedUvProbe (the helper): a hung probe times out, the WHOLE tree (root and
#        grandchild) is dead when it returns, killConfirmed is reported; stdin is closed at start
#        (a probe that reads stdin sees EOF instead of hanging); exit codes pass through.
#   P  — Invoke-ParkedHumansProbe: payload via `--input <tmp>`; on timeout fail-closed with an
#        `errors[0]` row whose reason says "timed out"; the temp file is gone on both paths.
#   S  — head-skip decide / commit-launch / commit-terminal: `--candidates` / `--payload-file`,
#        never inline `--payload`; a payload with quotes, newlines and non-ASCII round-trips
#        through the file byte-exactly; temp file gone on both paths.
#   R  — Invoke-PredictedResourceProbe: `--input <tmp>`, no `--stdin-json`, no `--repo-dir` in argv;
#        plus one REAL end-to-end run through uv against scripts/resolve_resource.py.
#   T  — temp-file hygiene: a locked file yields a WARN line and no exception; the startup sweep
#        removes only `mindwire-probe-*.json` older than the age bound.
#   U  — -UvOptions (Bohr msg-5611 §2): inserted between `uv run` and `python`; without it the
#        command line is exactly what it was, and only Get-FailureClass passes it.
#   F  — Get-FailureClass (msg-5611 §3): `-m spirrow_mindwire.stall_ledger --input <tmp>` through
#        the helper; label on success; 'unknown' — never an exception — on timeout / non-zero exit /
#        no non-empty stdout line; TIMEOUT label=failure-class logged; temp file gone on every path.
#
# Same lift-from-AST pattern as Test-SweepHeadCache.ps1 (dot-sourcing would launch the sweep).

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$sweepScript = Join-Path $repoRoot 'deploy/run-conductor-scheduled.ps1'
if (-not (Test-Path -LiteralPath $sweepScript)) { throw "sweep script not found: $sweepScript" }

$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sweepScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) {
    $parseErrors | ForEach-Object { Write-Host "PARSE ERROR line $($_.Extent.StartLineNumber): $($_.Message)" }
    throw 'deploy/run-conductor-scheduled.ps1 does not parse'
}

$script:logLines = [System.Collections.Generic.List[string]]::new()
function Write-Log { param([string]$Message) $script:logLines.Add($Message) }

$functions = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
function Import-SweepFunction {
    param([string]$Name)
    $fn = $functions | Where-Object { $_.Name -eq $Name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $Name" }
    Invoke-Expression $fn.Extent.Text
    # Invoke-Expression defines in this function's scope; re-export to script scope.
    Set-Item -Path "function:script:$Name" -Value (Get-Item "function:$Name").ScriptBlock
}

# The wrapper's top-level settings the lifted functions read. Read their production values from the
# AST so the test notices if a default is removed, then override what the test needs.
$assigns = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] }, $false)
function Get-TopLevelValue {
    param([string]$Name)
    $a = $assigns | Where-Object { $_.Left.Extent.Text -eq "`$$Name" } | Select-Object -First 1
    if (-not $a) { throw "top-level setting not found in sweep script: `$$Name" }
    return (Invoke-Expression $a.Right.Extent.Text)
}

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host "  PASS  $Name" }
    else { Write-Host "  FAIL  $Name — expected [$Expected], got [$Actual]"; $script:failures++ }
}
function CheckTrue { param([string]$Name, [bool]$Cond) Check $Name $true $Cond }

Write-Host 'Settings — every probe has a bound, and parked-humans defaults to 120 s'
foreach ($n in 'HeadSkipProbeTimeoutSeconds', 'HeadProbeTimeoutSeconds', 'ParkedHumansProbeTimeoutSeconds',
               'ControlProbeTimeoutSeconds', 'PredictedResourceProbeTimeoutSeconds', 'GateBootstrapProbeTimeoutSeconds',
               'FailureClassProbeTimeoutSeconds') {
    $v = Get-TopLevelValue $n
    CheckTrue "$n is a positive bound ($v)" ($v -is [int] -and $v -gt 0)
}
Check 'ParkedHumansProbeTimeoutSeconds = 120' 120 (Get-TopLevelValue 'ParkedHumansProbeTimeoutSeconds')
Check 'FailureClassProbeTimeoutSeconds = 120' 120 (Get-TopLevelValue 'FailureClassProbeTimeoutSeconds')
Check 'ProbeKillGraceMs = 5000' 5000 (Get-TopLevelValue 'ProbeKillGraceMs')
Check "ProbeInputFilePrefix = 'mindwire-probe-'" 'mindwire-probe-' (Get-TopLevelValue 'ProbeInputFilePrefix')
Check 'ProbeInputFileMaxAgeMinutes = 60' 60 (Get-TopLevelValue 'ProbeInputFileMaxAgeMinutes')

Write-Host 'Census — no unbounded `& uv` and no `$payload |` stdin feed left in the sweep script'
# NO allowance (Bohr msg-5611 §4): the last unbounded call — Get-FailureClass feeding the session-log
# tail to `uv run ... -m spirrow_mindwire.stall_ledger` on stdin — now goes through
# Invoke-BoundedUvProbe. Every `uv` launch in the sweep script must go through the helper, so the
# count of direct `uv` commands is ZERO, with no function exempt.
$uvCalls = $ast.FindAll({
        param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
        $n.GetCommandName() -eq 'uv' }, $true)
Check 'no direct `uv` command invocations anywhere (no allowance)' 0 @($uvCalls).Count
# Any pipeline that feeds a command started with `&` or `uv` is a stdin feed of a child process —
# the shape that hung in msg-5322, whatever the variable on the left is called.
$childStdinFeeds = $ast.FindAll({
        param($n) $n -is [System.Management.Automation.Language.PipelineAst] -and
        @($n.PipelineElements | Select-Object -Skip 1 | Where-Object {
                $_ -is [System.Management.Automation.Language.CommandAst] -and
                ($_.InvocationOperator -eq [System.Management.Automation.Language.TokenKind]::Ampersand -or $_.GetCommandName() -eq 'uv') }).Count -gt 0 }, $true)
Check 'no pipeline feeds stdin into `& ...` or `uv ...`' 0 @($childStdinFeeds).Count
$stdinFeeds = $ast.FindAll({
        param($n) $n -is [System.Management.Automation.Language.PipelineAst] -and
        $n.PipelineElements.Count -ge 2 -and
        $n.PipelineElements[0].Extent.Text -match '^\$payload\w*$' -and
        $n.PipelineElements[1].Extent.Text -match '^&' }, $true)
Check 'no `$payload | & ...` stdin feeds' 0 @($stdinFeeds).Count
$inlinePayload = $ast.FindAll({
        param($n) $n -is [System.Management.Automation.Language.StringConstantExpressionAst] -and $n.Value -eq '--payload' }, $true)
Check "no inline '--payload' argument anywhere" 0 @($inlinePayload).Count

# --- private dirs -------------------------------------------------------------------------------
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-bounded-probe-test-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $scratch | Out-Null
$probeDir = Join-Path $scratch 'probe-inputs'
New-Item -ItemType Directory -Path $probeDir | Out-Null

$ProbeKillGraceMs = 5000
$ProbeInputFilePrefix = 'mindwire-probe-'
$ProbeInputFileMaxAgeMinutes = 60
$ProbeInputDirectory = $probeDir

foreach ($name in 'Get-BoundedProbeCommandLine', 'Invoke-BoundedUvProbe', 'Get-ProbeOutputLines', 'Get-ProbeJsonLine',
                  'New-ProbeInputFile', 'Remove-ProbeInputFile', 'Remove-StaleProbeInputFiles') {
    Import-SweepFunction $name
}
$pwshExe = (Get-Process -Id $PID).Path
$fakeLauncher = @($pwshExe, '-NoProfile', '-NonInteractive', '-File')

function Test-ProcessAlive { param([int]$Id) return ($null -ne (Get-Process -Id $Id -ErrorAction SilentlyContinue)) }

try {
    # --- H: the helper ---------------------------------------------------------------------------
    Write-Host 'H1 — a hung probe is bounded and its whole tree is killed'
    $hang = Join-Path $scratch 'hang.ps1'
    $childPidFile = Join-Path $scratch 'grandchild.pid'
    Set-Content -LiteralPath $hang -Encoding utf8 -Value @'
param([string]$PidFile)
$gc = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList @('-NoProfile', '-Command', 'Start-Sleep 600') -PassThru -NoNewWindow
Set-Content -LiteralPath $PidFile -Value $gc.Id
Start-Sleep 600
'@
    $script:logLines.Clear()
    $r = Invoke-BoundedUvProbe -Launcher $fakeLauncher -Arguments @($hang, $childPidFile) -TimeoutSeconds 8 -Label 'h1'
    CheckTrue 'timedOut = $true' $r.timedOut
    CheckTrue 'killConfirmed = $true' $r.killConfirmed
    Check 'ok = $false' $false $r.ok
    CheckTrue 'returned well before the probe would have (elapsed < 30 s)' ($r.elapsedSec -lt 30)
    CheckTrue 'root PID is dead on return' (-not (Test-ProcessAlive $r.pid))
    CheckTrue 'grandchild PID was recorded before the bound fired' (Test-Path -LiteralPath $childPidFile)
    if (Test-Path -LiteralPath $childPidFile) {
        $gcPid = [int](Get-Content -LiteralPath $childPidFile -Raw).Trim()
        $deadline = (Get-Date).AddSeconds(5)
        while ((Test-ProcessAlive $gcPid) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 100 }
        CheckTrue 'grandchild PID is dead (tree kill, not root-only kill)' (-not (Test-ProcessAlive $gcPid))
        if (Test-ProcessAlive $gcPid) { Stop-Process -Id $gcPid -Force -ErrorAction SilentlyContinue }
    }
    CheckTrue 'TIMEOUT line logged with label, elapsed and pid' (@($script:logLines | Where-Object { $_ -match "^TIMEOUT label=h1 elapsed=[\d.]+s pid=$($r.pid)\b" }).Count -eq 1)
    CheckTrue 'no KILL-UNCONFIRMED line when the kill was confirmed' (@($script:logLines | Where-Object { $_ -like 'KILL-UNCONFIRMED*' }).Count -eq 0)
    CheckTrue 'error says timed out' ($r.error -like 'timed out after 8s*')

    Write-Host 'H2 — stdin is closed at start: a probe that reads stdin sees EOF, not a hang'
    $reader = Join-Path $scratch 'reader.ps1'
    Set-Content -LiteralPath $reader -Encoding utf8 -Value @'
$in = [Console]::In.ReadToEnd()
[Console]::Error.WriteLine('diagnostic on stderr')
Write-Output ('{"stdin_len": ' + $in.Length + '}')
exit 0
'@
    $r = Invoke-BoundedUvProbe -Launcher $fakeLauncher -Arguments @($reader) -TimeoutSeconds 30 -Label 'h2'
    Check 'ok = $true' $true $r.ok
    Check 'timedOut = $false' $false $r.timedOut
    Check 'exit code 0' 0 $r.code
    Check 'stdin was empty (EOF at start)' '{"stdin_len": 0}' (Get-ProbeJsonLine -Result $r)
    CheckTrue 'stderr captured separately' ($r.stderr -like '*diagnostic on stderr*')
    $lines = Get-ProbeOutputLines -Result $r
    CheckTrue 'output lines carry stdout then stderr' ($lines.Count -eq 2 -and $lines[0] -like '{*' -and $lines[1] -eq 'diagnostic on stderr')

    Write-Host 'H3 — a non-zero exit passes through as ok=$true with the code (policy is the caller''s)'
    $fail = Join-Path $scratch 'fail.ps1'
    Set-Content -LiteralPath $fail -Encoding utf8 -Value 'exit 7'
    $r = Invoke-BoundedUvProbe -Launcher $fakeLauncher -Arguments @($fail) -TimeoutSeconds 30 -Label 'h3'
    Check 'ok = $true' $true $r.ok
    Check 'code = 7' 7 $r.code

    Write-Host 'H4 — a launcher that cannot start is an error result, not an exception'
    $r = Invoke-BoundedUvProbe -Launcher @('mindwire-no-such-executable-xyz') -Arguments @('x') -TimeoutSeconds 5 -Label 'h4'
    Check 'ok = $false' $false $r.ok
    CheckTrue 'error names the start failure' ($r.error -like 'cannot start*')

    # --- SG: Invoke-SummonGit goes through the bounded helper (PR #475 review) -------------------
    # It used to carry a private copy of the bound that swallowed a failed Kill() and still said
    # "(killed)". Now it is a thin call into the helper above; these pin that it inherits the bound,
    # the tree kill, the exit-code pass-through and the no-prompt environment.
    Import-SweepFunction 'Invoke-SummonGit'
    $sgRepo = Join-Path $scratch 'sg-repo'
    New-Item -ItemType Directory -Path $sgRepo | Out-Null

    Write-Host 'SG1 — a hung git is bounded and killed (killConfirmed), never reported as a success'
    $sgHang = Join-Path $scratch 'sg-hang.ps1'
    Set-Content -LiteralPath $sgHang -Encoding utf8 -Value 'Start-Sleep 600'
    $script:logLines.Clear()
    $r = Invoke-SummonGit -RepoDir $sgRepo -GitArgs @('fetch', 'origin') -TimeoutSeconds 3 -Launcher ($fakeLauncher + @($sgHang))
    Check 'ok = $false' $false $r.ok
    CheckTrue 'timedOut = $true' $r.timedOut
    CheckTrue 'killConfirmed = $true' $r.killConfirmed
    CheckTrue 'root PID is dead on return' (-not (Test-ProcessAlive $r.pid))
    CheckTrue 'error says timed out' ($r.error -like 'timed out after 3s*')
    CheckTrue 'TIMEOUT line names the git subcommand' (@($script:logLines | Where-Object { $_ -match '^TIMEOUT label=summon-git-fetch ' }).Count -eq 1)

    Write-Host 'SG2 — argv is `-C <repo> <args>`, GIT_TERMINAL_PROMPT=0, exit code and stdout pass through'
    $sgEcho = Join-Path $scratch 'sg-echo.ps1'
    Set-Content -LiteralPath $sgEcho -Encoding utf8 -Value @'
Write-Output (($args -join '|') + '#' + $env:GIT_TERMINAL_PROMPT)
exit 3
'@
    $r = Invoke-SummonGit -RepoDir $sgRepo -GitArgs @('rev-parse', '--verify') -TimeoutSeconds 30 -Launcher ($fakeLauncher + @($sgEcho))
    Check 'ok = $true' $true $r.ok
    Check 'code = 3' 3 $r.code
    Check 'argv and env seen by the child' "-C|$sgRepo|rev-parse|--verify#0" "$($r.stdout)".Trim()

    # --- caller tests: stub the helper, record what it was handed ---------------------------------
    $script:probeCalls = [System.Collections.Generic.List[object]]::new()
    $script:probeMode = 'ok'
    $script:probeStdout = ''
    function Invoke-BoundedUvProbe {
        param([string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label, [int]$KillGraceMs, [string]$WorkingDirectory, [string[]]$Launcher, [string[]]$UvOptions)
        $fileArg = $null
        foreach ($flag in '--input', '--candidates', '--payload-file') {
            $i = [array]::IndexOf($Arguments, $flag)
            if ($i -ge 0) { $fileArg = $Arguments[$i + 1] }
        }
        $content = $null
        if ($fileArg -and (Test-Path -LiteralPath $fileArg)) { $content = [System.IO.File]::ReadAllBytes($fileArg) }
        $script:probeCalls.Add(@{ Arguments = $Arguments; TimeoutSeconds = $TimeoutSeconds; Label = $Label; File = $fileArg; Bytes = $content })
        if ($script:probeMode -eq 'timeout') {
            return @{ ok = $false; timedOut = $true; killConfirmed = $true; code = $null; stdout = ''; stderr = '';
                elapsedSec = [double]$TimeoutSeconds; pid = 4242; error = "timed out after ${TimeoutSeconds}s (process tree killed)" }
        }
        return @{ ok = $true; timedOut = $false; killConfirmed = $false; code = 0; stdout = $script:probeStdout; stderr = '';
            elapsedSec = 0.1; pid = 4242; error = $null }
    }
    function Get-ProbeInputLeftovers { return @(Get-ChildItem -LiteralPath $probeDir -File) }

    $HeadSkipProbeTimeoutSeconds = 111
    $ParkedHumansProbeTimeoutSeconds = 120
    $PredictedResourceProbeTimeoutSeconds = 113
    foreach ($name in 'Invoke-ParkedHumansProbe', 'Invoke-HeadSkipDecide', 'Invoke-HeadSkipCommitLaunch',
                      'Invoke-HeadSkipCommitTerminal', 'Invoke-PredictedResourceProbe') {
        Import-SweepFunction $name
    }

    # --- P: parked-humans ------------------------------------------------------------------------
    Write-Host 'P1 — parked-humans normal path: --input <tmp>, parse, temp file removed'
    $cands = @(@{ project = 'p1'; thread_id = 'T-a' }, @{ project = 'p1'; thread_id = 'T-b' }, @{ project = 'other'; thread_id = 'T-x' })
    $heads = @{ p1 = @{ 'T-a' = 'msg-1' } }
    $script:probeCalls.Clear(); $script:probeMode = 'ok'
    $script:probeStdout = "uv noise`n" + '{"project":"p1","polled":2,"parked":[{"thread_id":"T-a","head_msg_id":"msg-1","token":"human"}],"errors":[]}'
    $res = Invoke-ParkedHumansProbe -Project 'p1' -Candidates $cands -HeadsByProject $heads
    Check 'one probe call' 1 $script:probeCalls.Count
    $call = $script:probeCalls[0]
    CheckTrue "argv has --project p1 and --input <file>" (($call.Arguments -join ' ') -match '--project p1 --input ')
    Check 'bound = $ParkedHumansProbeTimeoutSeconds' 120 $call.TimeoutSeconds
    CheckTrue 'temp file named mindwire-probe-parked-humans-p1-*.json' ((Split-Path -Leaf $call.File) -like 'mindwire-probe-parked-humans-p1-*.json')
    $sent = [System.Text.Encoding]::UTF8.GetString($call.Bytes) | ConvertFrom-Json
    Check 'payload carried the project''s 2 candidates only' 2 @($sent.candidates).Count
    Check 'payload carried the head from the head probe' 'msg-1' (@($sent.candidates | Where-Object { $_.thread_id -eq 'T-a' })[0].head_msg_id)
    Check 'parsed 1 parked entry' 1 @($res.parked).Count
    Check 'parked key' 'p1/T-a' $res.parked[0].key
    Check 'polled = 2' 2 $res.polled
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'P2 — parked-humans timeout: fail-closed, error row says timed out, temp file removed'
    $script:probeCalls.Clear(); $script:probeMode = 'timeout'; $script:logLines.Clear()
    $res = Invoke-ParkedHumansProbe -Project 'p1' -Candidates $cands -HeadsByProject $heads
    Check 'no parked entries' 0 @($res.parked).Count
    Check 'polled = 0' 0 $res.polled
    Check 'one error row' 1 @($res.errors).Count
    Check "errors[0].thread_id = '__probe__'" '__probe__' $res.errors[0].thread_id
    CheckTrue "errors[0].reason contains 'timed out'" ($res.errors[0].reason -like '*timed out*')
    Check 'errors[0].reason verbatim' 'timed out after 120s (process tree killed)' $res.errors[0].reason
    CheckTrue 'a log line names the timeout' (@($script:logLines | Where-Object { $_ -like 'parked-humans probe `[p1`] timed out*' }).Count -eq 1)
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count

    # --- S: head-skip ----------------------------------------------------------------------------
    $stateFile = Join-Path $scratch 'head_skip_state.json'
    Write-Host 'S1 — head-skip decide: --candidates <tmp>, temp file removed on both paths'
    $script:probeCalls.Clear(); $script:probeMode = 'ok'
    $script:probeStdout = '{"verdicts":[{"thread_id":"T-a","verdict":"LAUNCH"}]}'
    $res = Invoke-HeadSkipDecide -Project 'p1' -Candidates @(@{ thread_id = 'T-a'; head_msg_id = 'msg-1'; control_state = 'run' }) -StateFilePath $stateFile
    Check 'ok' $true $res.ok
    Check 'verdict parsed' 'LAUNCH' $res.verdicts['T-a'].verdict
    CheckTrue 'argv has --candidates <file>' ($null -ne $script:probeCalls[0].File -and ($script:probeCalls[0].Arguments -contains '--candidates'))
    Check 'bound = $HeadSkipProbeTimeoutSeconds' 111 $script:probeCalls[0].TimeoutSeconds
    Check 'candidates file is a JSON array of 1' 1 @([System.Text.Encoding]::UTF8.GetString($script:probeCalls[0].Bytes) | ConvertFrom-Json).Count
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count
    $script:probeMode = 'timeout'
    $res = Invoke-HeadSkipDecide -Project 'p1' -Candidates @(@{ thread_id = 'T-a' }) -StateFilePath $stateFile
    Check 'timeout -> ok=$false (systemic, caller fails closed)' $false $res.ok
    CheckTrue 'timeout error is named' ($res.error -like '*timed out*')
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'S2 — commit-launch: --payload-file, never --payload; hostile payload round-trips byte-exactly'
    $hostile = [ordered]@{
        thread_id   = 'T-"quoted" \back\slash'
        head_msg_id = "line1`nline2`r`nline3"
        note        = '日本語 — ünïcödé “smart” ''single'' & | < > %PATH% $env:X `tick'
    }
    $expectedJson = ConvertTo-Json -InputObject $hostile -Depth 6 -Compress
    $script:probeCalls.Clear(); $script:probeMode = 'ok'
    $script:probeStdout = '{"record":{"launches_same_head":1,"head_msg_id_at_launch":"msg-1"}}'
    $res = Invoke-HeadSkipCommitLaunch -Payload $hostile -StateFilePath $stateFile
    Check 'ok' $true $res.ok
    Check 'launches_same_head read back' 1 $res.launches_same_head
    $argv = $script:probeCalls[0].Arguments
    CheckTrue "argv has '--payload-file'" ($argv -contains '--payload-file')
    CheckTrue "argv has no '--payload'" (-not ($argv -contains '--payload'))
    CheckTrue 'no argv element carries the JSON' (-not ($argv | Where-Object { $_ -like '*thread_id*' }))
    $bytes = $script:probeCalls[0].Bytes
    CheckTrue 'file has no UTF-8 BOM' (-not ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF))
    Check 'file content == the JSON the wrapper built (byte-exact UTF-8)' $expectedJson ([System.Text.UTF8Encoding]::new($false, $true).GetString($bytes))
    $back = [System.Text.Encoding]::UTF8.GetString($bytes) | ConvertFrom-Json
    Check 'round-trip: thread_id' $hostile.thread_id $back.thread_id
    Check 'round-trip: newlines' $hostile.head_msg_id $back.head_msg_id
    Check 'round-trip: non-ASCII and shell metacharacters' $hostile.note $back.note
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count
    $script:probeMode = 'timeout'
    $res = Invoke-HeadSkipCommitLaunch -Payload $hostile -StateFilePath $stateFile
    Check 'timeout -> ok=$false (fail-closed)' $false $res.ok
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'S3 — commit-terminal: --payload-file, never --payload; temp file removed on both paths'
    $script:probeCalls.Clear(); $script:probeMode = 'ok'; $script:probeStdout = '{}'
    $res = Invoke-HeadSkipCommitTerminal -ThreadId 'T-"q"' -StopReason "human`nx" -HeadMsgId 'msg-9' -StateFilePath $stateFile
    Check 'ok' $true $res.ok
    $argv = $script:probeCalls[0].Arguments
    CheckTrue "argv has '--payload-file'" ($argv -contains '--payload-file')
    CheckTrue "argv has no '--payload'" (-not ($argv -contains '--payload'))
    $back = [System.Text.Encoding]::UTF8.GetString($script:probeCalls[0].Bytes) | ConvertFrom-Json
    Check 'round-trip: thread_id with quotes' 'T-"q"' $back.thread_id
    Check 'round-trip: reason with newline' "human`nx" $back.reason
    Check 'no claim fields when none passed' $false ($back.PSObject.Properties.Name -contains 'claim_verdict')
    $script:probeCalls.Clear()
    $res = Invoke-HeadSkipCommitTerminal -ThreadId 'T-a' -StopReason 'claim_refused' -HeadMsgId 'msg-9' -StateFilePath $stateFile `
        -ClaimVerdict 'duplicate' -ClaimHolders 'aaaa-1:local_dead'
    $back = [System.Text.Encoding]::UTF8.GetString($script:probeCalls[0].Bytes) | ConvertFrom-Json
    Check 'claim_verdict passed to commit-terminal' 'duplicate' $back.claim_verdict
    Check 'claim_holders passed to commit-terminal' 'aaaa-1:local_dead' $back.claim_holders
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count
    $script:probeMode = 'timeout'
    $res = Invoke-HeadSkipCommitTerminal -ThreadId 'T-a' -StopReason 'human' -HeadMsgId 'msg-9' -StateFilePath $stateFile
    Check 'timeout -> ok=$false (caller logs, fail-open)' $false $res.ok
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count

    # --- R: predicted-resource -------------------------------------------------------------------
    Write-Host 'R1 — predicted-resource: --input <tmp>; no --stdin-json, no --repo-dir in argv'
    $dirs = @('C:\a b\one', 'C:\"two"', 'D:\日本語')
    $script:probeCalls.Clear(); $script:probeMode = 'ok'
    $script:probeStdout = '{"resolutions":[{"repo_dir":"C:\\a b\\one","resource":"github.com/o/r","reason":null}]}'
    $map = Invoke-PredictedResourceProbe -RepoDirs $dirs
    $argv = $script:probeCalls[0].Arguments
    CheckTrue "argv has '--input'" ($argv -contains '--input')
    CheckTrue "argv has no '--stdin-json'" (-not ($argv -contains '--stdin-json'))
    CheckTrue "argv has no '--repo-dir'" (-not ($argv -contains '--repo-dir'))
    Check 'bound = $PredictedResourceProbeTimeoutSeconds' 113 $script:probeCalls[0].TimeoutSeconds
    $sent = [System.Text.Encoding]::UTF8.GetString($script:probeCalls[0].Bytes) | ConvertFrom-Json
    Check 'payload repo_dirs round-trip' ($dirs -join '|') (@($sent.repo_dirs) -join '|')
    Check 'parsed resolution' 'github.com/o/r' $map['C:\a b\one'].predicted_resource
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count
    $script:probeMode = 'timeout'
    $map = Invoke-PredictedResourceProbe -RepoDirs $dirs
    Check 'timeout -> $null (fail-open)' $null $map
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'R2 — end to end through the REAL helper and uv: resolve_resource.py --input'
    Remove-Item function:script:Invoke-BoundedUvProbe -ErrorAction SilentlyContinue
    Remove-Item function:Invoke-BoundedUvProbe -ErrorAction SilentlyContinue
    Import-SweepFunction 'Invoke-BoundedUvProbe'
    $PredictedResourceProbeTimeoutSeconds = 120
    # A layout whose update marker is absent, so the real uv probe is allowed to start (gate PR-b2 r1 #1).
    $script:daemonLayout = @{ MarkerPath = (Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-no-marker-" + [guid]::NewGuid().ToString('N') + '.json')) }
    $script:logLines.Clear()
    $map = Invoke-PredictedResourceProbe -RepoDirs @('not-absolute', 'also-not-absolute')
    CheckTrue "real run returned a map (log: $($script:logLines -join ' / '))" ($null -ne $map)
    if ($null -ne $map) {
        Check 'both repo_dirs resolved (to a reason)' 2 $map.Count
        CheckTrue 'relative path yields an empty resource with a reason' ($map['not-absolute'].predicted_resource -eq '' -and $map['not-absolute'].reason -ne '')
    }
    Check 'temp file removed (real run)' 0 (Get-ProbeInputLeftovers).Count

    # --- U: -UvOptions ---------------------------------------------------------------------------
    Write-Host 'U1 — Get-BoundedProbeCommandLine: UvOptions go between `uv run` and `python`; absent = unchanged'
    $default = @('uv', 'run', 'python')
    $argvIn = @('scripts\x.py', '--input', 'C:\t m p\f.json')
    Check 'no UvOptions -> Launcher + Arguments, element for element' (($default + $argvIn) -join '|') ((Get-BoundedProbeCommandLine -Launcher $default -Arguments $argvIn) -join '|')
    Check 'empty UvOptions -> the same' (($default + $argvIn) -join '|') ((Get-BoundedProbeCommandLine -Launcher $default -UvOptions @() -Arguments $argvIn) -join '|')
    Check 'UvOptions inserted after `uv run`, before `python`' 'uv|run|--directory|C:\r o o t|--quiet|python|-m|mod|--input|f' `
        ((Get-BoundedProbeCommandLine -Launcher $default -UvOptions @('--directory', 'C:\r o o t', '--quiet') -Arguments @('-m', 'mod', '--input', 'f')) -join '|')
    $threw = $false
    try { $null = Get-BoundedProbeCommandLine -Launcher @('pwsh', '-File') -UvOptions @('--quiet') -Arguments @('x') } catch { $threw = $true }
    CheckTrue 'UvOptions with a launcher too short to hold them is refused, not silently misplaced' $threw
    foreach ($bad in @(@('pwsh', '-NoProfile', '-File'), @('uv', 'tool', 'python'), @('uvx', 'run', 'python'))) {
        $threw = $false
        try { $null = Get-BoundedProbeCommandLine -Launcher $bad -UvOptions @('--quiet') -Arguments @('x') } catch { $threw = $true }
        CheckTrue "UvOptions with a non-'uv run' launcher ($($bad -join ' ')) is refused, not injected at index 2" $threw
    }
    Check 'a path-qualified uv.exe launcher is accepted' 'C:\bin\uv.exe|run|--quiet|python|x' `
        ((Get-BoundedProbeCommandLine -Launcher @('C:\bin\uv.exe', 'run', 'python') -UvOptions @('--quiet') -Arguments @('x')) -join '|')
    # Both separators, on every OS: CI runs on Linux, where System.IO.Path does not split on `\`.
    Check 'a POSIX path-qualified uv launcher is accepted' '/usr/local/bin/uv|run|--quiet|python|x' `
        ((Get-BoundedProbeCommandLine -Launcher @('/usr/local/bin/uv', 'run', 'python') -UvOptions @('--quiet') -Arguments @('x')) -join '|')
    # Gate PR-b2 r1 #1: a uv probe never starts while the update marker is present; once it is gone
    # the probe is attempted (a missing uv path, so nothing real runs); a non-uv launcher is unaffected.
    $savedLayout = Get-Variable -Name daemonLayout -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    $mkDir = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-probe-marker-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $mkDir | Out-Null
    try {
        $script:daemonLayout = @{ MarkerPath = (Join-Path $mkDir 'daemon-update.json') }
        Set-Content -LiteralPath $script:daemonLayout.MarkerPath -Value '{"phase":"deps"}'
        $r = Invoke-BoundedUvProbe -Launcher @('uv', 'run', 'python') -Arguments @('-c', '1') -TimeoutSeconds 5 -Label 'm1'
        Check 'update marker: present -> uv probe not ok' $false $r.ok
        CheckTrue 'update marker: present -> refused, nothing started' (($r.error -like 'probe not started `[update-marker-present`]*') -and ($null -eq $r.pid)) "$($r.error) pid=$($r.pid)"
        $r = Invoke-BoundedUvProbe -Launcher @('C:\bin\uv.exe', 'run', 'python') -Arguments @('-c', '1') -TimeoutSeconds 5 -Label 'm2'
        CheckTrue 'update marker: present -> path-qualified uv.exe refused too' ($r.error -like 'probe not started `[update-marker-present`]*') "$($r.error)"
        Remove-Item -LiteralPath $script:daemonLayout.MarkerPath -Force
        $r = Invoke-BoundedUvProbe -Launcher @('mindwire-no-such-uv-dir/uv', 'run', 'python') -Arguments @('-c', '1') -TimeoutSeconds 5 -Label 'm3'
        CheckTrue 'update marker: absent -> the uv probe is not refused by the gate' ($r.error -notlike 'probe not started*') "$($r.error)"
        $r = Invoke-BoundedUvProbe -Launcher @('mindwire-no-such-executable-xyz') -Arguments @('x') -TimeoutSeconds 5 -Label 'm4'
        CheckTrue 'update marker: a non-uv launcher is not gated by it' ($r.error -notlike 'probe not started*') "$($r.error)"
    }
    finally {
        $script:daemonLayout = $savedLayout
        Remove-Item -LiteralPath $mkDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $r = Invoke-BoundedUvProbe -Launcher @('pwsh', '-File') -UvOptions @('--quiet') -Arguments @('x') -TimeoutSeconds 5 -Label 'u1'
    Check 'the helper turns that refusal into an error result (ok = $false)' $false $r.ok
    CheckTrue 'error names the invalid command line' ($r.error -like 'invalid command line:*')

    Write-Host 'U2 — only Get-FailureClass passes -UvOptions; the eight msg-5414 call sites and 1b do not'
    $helperCalls = @($ast.FindAll({
                param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
                $n.GetCommandName() -eq 'Invoke-BoundedUvProbe' }, $true))
    # +1 for Invoke-PrEventAdvanceTick (T-pr-event-advances-thread 1b): no -UvOptions, like the eight.
    # +2 for Invoke-HeadSkipRevertLaunch and Invoke-CloneCheck (T-clone-guard-pin-ignored-only-in-
    # mindwire D-3a / D-3c): no -UvOptions either.
    # +1 for Invoke-ParkWakeTick (T-next-line-carries-who-not-why Slice 3, D-7): no -UvOptions, like 1b.
    # +1 for Invoke-UnregisteredThreadsProbe (T-sweep-intake-and-quarantine-stalls msg-5889 D-2):
    # no -UvOptions either.
    # +1 for Invoke-SummonGit (T-human-call-priority-interrupt, PR #475 review): a git launcher, so
    # no -UvOptions (it passes -Environment instead).
    # -1 for the operator pass (T-operator-task-lane PR2, D1'), removed with the operator lane
    # (T-retire-operator-identity-and-scope-next-fermi PR-2b): its -Invoke scriptblock is gone.
    # +1 for Invoke-AutoGateTick (T-gate-fires-on-pr-open 1c): no -UvOptions, like 1b.
    # +1 for Invoke-CloneRecover (T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-0): no
    # -UvOptions, like Invoke-CloneCheck.
    # +1 for Invoke-CloneRetreat (same thread, PR-1a): no -UvOptions; passes -Environment.
    # +1 for the settled_close tick (T-done-disposition-auto-close boundary 6): the -Invoke
    # scriptblock handed to Invoke-SettledCloseTick, like the operator pass; no -UvOptions.
    # +1 for Get-JevMaterial (T-decider-conductor-hook 2e-2b-2): scripts/jev_material.py for the
    # material PUT's `jev`; no -UvOptions, like Invoke-ParkedHumansProbe.
    # +1 for Invoke-CloneRecover -Preserve (T-role-exit-leaves-clone-off-default-branch PR-A): a second
    # literal call in the same function; no -UvOptions, like the plain clone-recover call.
    # +1 for the hold acknowledgement via park (same thread, PR-B): the -Report scriptblock handed to
    # Invoke-HoldAckViaPark, like the operator pass; no -UvOptions.
    # +1 for Invoke-OpenPrsByProjectProbe (T-digest-lacks-project-liveness-view): the digest tick's
    # open-PR listing; no -UvOptions, like Invoke-UnregisteredThreadsProbe.
    # +1 for the ledger_drift tick (T-ledger-writeback-on-merge-and-thread-close-on-task-done): the
    # -Invoke scriptblock handed to Invoke-LedgerDriftTick, like settled_close; no -UvOptions.
    # +1 for the ledger_drift digest section (same thread, PR #585 gate objection 1): the -Invoke
    # scriptblock handed to Get-LedgerDriftDigestLines; no -UvOptions.
    # +1 for the second literal Invoke-UnregisteredThreadsProbe call (T-digest-lacks-project-liveness-
    # view, PR #544 gate advisory 3): --liveness only on the digest tick; no -UvOptions.
    # +1 for Invoke-ThreadReferencesProbe (T-thread-relations-unused-so-parallel-rule-cannot-be-checked):
    # the once-per-tick references index and digest lines; no -UvOptions, like the probes above.
    # +3 for the clone slot pool (T-ephemeral-impl-clone-slot-per-thread A3): Invoke-SlotPrep,
    # Invoke-SlotFinish and Invoke-SlotLease, each a literal `-m spirrow_mindwire.cli <sub>` argv
    # checked by tests/test_bounded_probe_cli_contract.py; no -UvOptions.
    # +1 for the exit-8 slot-finish with --guard-reason (same thread, A5 D-5): a second literal call
    # in Invoke-SlotFinish, like Invoke-CloneRecover -Preserve; no -UvOptions.
    # +1 for Invoke-QuarantineGc (same thread, A5 D-6): -m spirrow_mindwire.cli quarantine-gc once per
    # slot-mode tick; no -UvOptions.
    # +1 for wip_gc (T-unified-stop-watchdog, msg-10652): the -Invoke scriptblock handed to
    # Invoke-WipGcDaily, once per day after the candidate loop; no -UvOptions.
    # +1 for Invoke-PrecedentsHealth (T-discretion-precedents-inject-into-role-turns, PR #679 ruling):
    # -m spirrow_mindwire.cli precedents-health once per tick; no -UvOptions.
    # +1 for session-board-audit (T-session-board-rows-leak-without-host-crash D-3): the -Invoke
    # scriptblock handed to Invoke-SessionBoardAuditHourly, at most once an hour after the candidate
    # loop; -m spirrow_mindwire.cli session-board-audit; no -UvOptions.
    # +2 for the scheduled PR-review sweep (T-pr-review-threads-outlive-their-prs msg-11654): the -Invoke
    # scriptblocks handed to Invoke-PrReviewSweepScheduledRun and Get-PrReviewSweepDigestLines, once per
    # digest, like ledger_drift; no -UvOptions.
    # +1 for Get-OperatorWorkMaterial (same thread, PR-3): -m spirrow_mindwire.decision_request.
    # operator_material for the operator-work material PUT, only while
    # MINDWIRE_MATERIAL_PUT_OPERATOR_WORK=on; no -UvOptions, like Get-JevMaterial.
    # +1 for ownership-push (T-conductor-pushes-ownership-evidence B4): the -Invoke scriptblock handed
    # to Invoke-OwnershipPushTick, at most once per 15 min after the candidate loop;
    # -m spirrow_mindwire.cli ownership-push; no -UvOptions.
    # +1 for Invoke-ReferBackTickCli (T-decision-composer-prompt-v4-question-etiquette, PR #770 gate
    # round 1 objection 3): -m spirrow_mindwire.decision_request.refer_back_tick once per sweep after
    # the saves; reached only with an explicit -Launcher (the adapter tests' seam) -- by default the
    # tick runs through Invoke-DaemonPythonBounded (PR-b2); no -UvOptions.
    # +1 for the executor-recover gate (ADR-2026-10-09-23 4c-3b): the -Invoke scriptblock handed to
    # Invoke-ExecutorRecoverGate once per tick before the candidate loop, run only when
    # [executor_pool].executor_recover is on; -m spirrow_mindwire.cli executor-recover; no -UvOptions.
    Check 'forty-one helper call sites in the sweep script' 41 $helperCalls.Count
    $withUvOptions = @($helperCalls | Where-Object { $_.CommandElements | Where-Object {
                $_ -is [System.Management.Automation.Language.CommandParameterAst] -and $_.ParameterName -eq 'UvOptions' } })
    Check 'exactly one call site passes -UvOptions' 1 $withUvOptions.Count
    if ($withUvOptions.Count -eq 1) {
        $p = $withUvOptions[0].Parent
        while ($p -and $p -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) { $p = $p.Parent }
        Check '... and it is Get-FailureClass' 'Get-FailureClass' $p.Name
    }

    # --- F: Get-FailureClass ---------------------------------------------------------------------
    $realHelper = (Get-Item function:Invoke-BoundedUvProbe).ScriptBlock
    Set-Item -Path function:script:Invoke-RealBoundedUvProbe -Value $realHelper
    Import-SweepFunction 'Get-FailureClass'
    $FailureClassProbeTimeoutSeconds = 117
    $fcRoot = Join-Path $scratch 'fc root'
    New-Item -ItemType Directory -Path $fcRoot | Out-Null
    $fcTail = @('first line', 'ClaudeCodeSdkDeliveryError: subtype=''error_during_execution''', '日本語 `tick` "q"')

    # Stub: records what Get-FailureClass handed the helper, and the temp file's bytes while it exists.
    $script:fcCalls = [System.Collections.Generic.List[object]]::new()
    $script:fcResult = $null
    function script:Invoke-BoundedUvProbe {
        param([string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label, [int]$KillGraceMs, [string]$WorkingDirectory, [string[]]$Launcher, [string[]]$UvOptions)
        $i = [array]::IndexOf($Arguments, '--input')
        $f = if ($i -ge 0) { $Arguments[$i + 1] } else { $null }
        $bytes = if ($f -and (Test-Path -LiteralPath $f)) { [System.IO.File]::ReadAllBytes($f) } else { $null }
        $script:fcCalls.Add(@{ Arguments = $Arguments; TimeoutSeconds = $TimeoutSeconds; Label = $Label
                WorkingDirectory = $WorkingDirectory; UvOptions = $UvOptions; File = $f; Bytes = $bytes })
        return $script:fcResult
    }
    function New-FcResult {
        param([bool]$Ok = $true, $Code = 0, [string]$Stdout = '')
        return @{ ok = $Ok; timedOut = $false; killConfirmed = $false; code = $Code; stdout = $Stdout; stderr = 'noise on stderr'
            elapsedSec = 0.1; pid = 4242; error = $(if ($Ok) { $null } else { 'x' }) }
    }

    Write-Host 'F1 — normal path: -m stall_ledger --input <tmp>, uv options, bound, label returned, temp file removed'
    $script:fcCalls.Clear(); $script:fcResult = New-FcResult -Stdout "`r`n   `nsdk-error-during-execution  `r`nsurplus line`n"
    $label = Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot
    Check 'returns the first non-empty stdout line, trimmed' 'sdk-error-during-execution' $label
    Check 'one helper call' 1 $script:fcCalls.Count
    $c = $script:fcCalls[0]
    Check "label = 'failure-class'" 'failure-class' $c.Label
    Check 'bound = $FailureClassProbeTimeoutSeconds' 117 $c.TimeoutSeconds
    Check 'argv = -m spirrow_mindwire.stall_ledger --input <tmp>' "-m|spirrow_mindwire.stall_ledger|--input|$($c.File)" ($c.Arguments -join '|')
    Check 'uv options = --directory <RepoRoot> --quiet' "--directory|$fcRoot|--quiet" ($c.UvOptions -join '|')
    Check 'working directory pinned to RepoRoot' $fcRoot $c.WorkingDirectory
    CheckTrue 'temp file named mindwire-probe-failure-class-*.json' ((Split-Path -Leaf $c.File) -like 'mindwire-probe-failure-class-*.json')
    Check 'temp file holds the tail joined by LF, UTF-8 without BOM' ($fcTail -join "`n") ([System.Text.UTF8Encoding]::new($false, $true).GetString($c.Bytes))
    CheckTrue 'no tail text in argv' (-not ($c.Arguments | Where-Object { $_ -like '*ClaudeCodeSdk*' }))
    Check 'temp file removed (normal)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'F2 — non-zero exit / no non-empty stdout line / not ok: unknown, temp file removed'
    $script:fcResult = New-FcResult -Code 2 -Stdout "sdk-error-during-execution`n"
    Check 'exit 2 -> unknown (stdout ignored)' 'unknown' (Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot)
    $script:fcResult = New-FcResult -Stdout ''
    Check 'empty stdout -> unknown' 'unknown' (Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot)
    $script:fcResult = New-FcResult -Stdout " `r`n`t`n "
    Check 'whitespace-only stdout -> unknown' 'unknown' (Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot)
    $script:fcResult = New-FcResult -Ok $false -Code $null -Stdout 'sdk-error-during-execution'
    Check 'ok = $false (start failure / unclosed streams) -> unknown' 'unknown' (Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot)
    Check 'temp file removed (all of the above)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'F3 — a helper that throws: unknown, no exception, temp file removed'
    function script:Invoke-BoundedUvProbe { throw 'boom' }
    $threw = $false
    try { $label = Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot } catch { $threw = $true }
    Check 'no exception' $false $threw
    Check 'unknown' 'unknown' $label
    Check 'temp file removed (throw)' 0 (Get-ProbeInputLeftovers).Count

    Write-Host 'F4 — timeout through the REAL helper: unknown, no exception, TIMEOUT label=failure-class logged, temp file removed'
    # The real helper with only the launcher swapped for a probe that hangs, so the bound, the tree
    # kill and the TIMEOUT log line are the production code paths. The -UvOptions Get-FailureClass
    # passes are dropped here only because the fake launcher is not uv.
    $fcHang = Join-Path $scratch 'fc-hang.ps1'
    Set-Content -LiteralPath $fcHang -Encoding utf8 -Value 'Start-Sleep 600'
    $script:fcSeen = $null
    function script:Invoke-BoundedUvProbe {
        param([string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label, [int]$KillGraceMs, [string]$WorkingDirectory, [string[]]$Launcher, [string[]]$UvOptions)
        $script:fcSeen = @{ Label = $Label; TimeoutSeconds = $TimeoutSeconds }
        return Invoke-RealBoundedUvProbe -Launcher $fakeLauncher -Arguments @($fcHang) -TimeoutSeconds 3 -Label $Label -WorkingDirectory $WorkingDirectory
    }
    $script:logLines.Clear()
    $threw = $false
    $label = $null
    try { $label = Get-FailureClass -SessionLogTail $fcTail -RepoRoot $fcRoot } catch { $threw = $true }
    Check 'no exception' $false $threw
    Check 'unknown' 'unknown' $label
    Check 'the production bound was requested' 117 $script:fcSeen.TimeoutSeconds
    CheckTrue "TIMEOUT label=failure-class logged (log: $($script:logLines -join ' / '))" (@($script:logLines | Where-Object { $_ -match '^TIMEOUT label=failure-class elapsed=[\d.]+s pid=\d+' }).Count -eq 1)
    Check 'temp file removed (timeout)' 0 (Get-ProbeInputLeftovers).Count
    Set-Item -Path function:script:Invoke-BoundedUvProbe -Value $realHelper

    # --- T: temp-file hygiene --------------------------------------------------------------------
    Write-Host 'T1 — an undeletable temp file: WARN logged, no exception escapes'
    # The delete failure is injected by shadowing Remove-Item, not by holding a FileShare.None
    # handle: on Linux (the CI runner) an open handle does not block unlink, so a real lock only
    # reproduces the failure on Windows. The shadow reproduces it on every platform.
    $locked = New-ProbeInputFile -Json '{}' -Label 'lock test'
    CheckTrue 'label is sanitised into the name' ((Split-Path -Leaf $locked) -like 'mindwire-probe-lock-test-*.json')
    $script:removeAttempts = 0
    $script:failRemove = $true
    # Flag-gated shadow: while $script:failRemove is set it fails like a locked file; otherwise it
    # passes straight through to the real cmdlet, so nothing after T1 is affected.
    function script:Remove-Item {
        if ($script:failRemove) {
            $script:removeAttempts++
            throw [System.IO.IOException]::new('The process cannot access the file because it is being used by another process.')
        }
        Microsoft.PowerShell.Management\Remove-Item @args
    }
    $script:logLines.Clear()
    $threw = $false
    try { Remove-ProbeInputFile -Path $locked -DelayMs 10 } catch { $threw = $true }
    finally { $script:failRemove = $false }
    Check 'no exception' $false $threw
    Check 'delete retried 3 times' 3 $script:removeAttempts
    CheckTrue 'WARN line names the path' (@($script:logLines | Where-Object { $_ -like "WARN probe temp file not removed: $locked (*being used by another process*" }).Count -eq 1)
    CheckTrue 'file still present after failed removal' (Test-Path -LiteralPath $locked)
    Remove-ProbeInputFile -Path $locked
    CheckTrue 'removable once the failure clears' (-not (Test-Path -LiteralPath $locked))

    Write-Host 'T2 — startup sweep removes only mindwire-probe-*.json older than the bound'
    $sweepDir = Join-Path $scratch 'sweep'
    New-Item -ItemType Directory -Path $sweepDir | Out-Null
    $old = Join-Path $sweepDir 'mindwire-probe-x-old.json'
    $new = Join-Path $sweepDir 'mindwire-probe-x-new.json'
    $otherOld = Join-Path $sweepDir 'someone-else-old.json'
    $oldTxt = Join-Path $sweepDir 'mindwire-probe-x-old.txt'
    foreach ($f in $old, $new, $otherOld, $oldTxt) { Set-Content -LiteralPath $f -Value '{}' }
    $past = (Get-Date).ToUniversalTime().AddMinutes(-61)
    foreach ($f in $old, $otherOld, $oldTxt) { (Get-Item -LiteralPath $f).LastWriteTimeUtc = $past }
    (Get-Item -LiteralPath $new).LastWriteTimeUtc = (Get-Date).ToUniversalTime().AddMinutes(-59)
    Remove-StaleProbeInputFiles -Directory $sweepDir
    CheckTrue 'old mindwire-probe-*.json removed' (-not (Test-Path -LiteralPath $old))
    CheckTrue 'recent mindwire-probe-*.json kept' (Test-Path -LiteralPath $new)
    CheckTrue 'old file with another prefix kept' (Test-Path -LiteralPath $otherOld)
    CheckTrue 'old mindwire-probe-* with another extension kept' (Test-Path -LiteralPath $oldTxt)

    # --- P: Invoke-PrEventAdvanceTick (T-pr-event-advances-thread 1b) — fail-open on the sweep ---
    Write-Host 'P — 1b tick: argv / bound / label, and every failure returns instead of throwing'
    Import-SweepFunction 'Get-ProbeJsonLine'
    Import-SweepFunction 'Invoke-PrEventAdvanceTick'
    # D-1 (T-sweep-preloop-overhead-exceeds-launch-budget): the heads file and the tail cache path.
    . (Join-Path $repoRoot 'deploy/lib/PreLoopBudget.ps1')
    # A real directory, not a literal drive path: Join-Path throws on a drive this host lacks (CI is Linux).
    $tailCacheDir = Join-Path $scratch 'tail-cache'
    $PrEventAdvanceProbeTimeoutSeconds = 311
    $sweepConfigPath = 'C:\cfg\sweep.json'
    $script:peCalls = [System.Collections.Generic.List[object]]::new()
    $script:peResult = $null
    $script:peThrow = $false
    function script:Invoke-BoundedUvProbe {
        param([string[]]$Arguments, [int]$TimeoutSeconds, [string]$Label, [int]$KillGraceMs, [string]$WorkingDirectory, [string[]]$Launcher, [string[]]$UvOptions)
        if ($script:peThrow) { throw 'boom' }
        $hi = [array]::IndexOf($Arguments, '--heads-json')
        $hj = if ($hi -ge 0) { Get-Content -Raw -LiteralPath $Arguments[$hi + 1] } else { $null }
        $script:peCalls.Add(@{ Arguments = $Arguments; TimeoutSeconds = $TimeoutSeconds; Label = $Label; UvOptions = $UvOptions; HeadsJson = $hj })
        return $script:peResult
    }
    $script:logLines.Clear()
    $script:peResult = @{ ok = $true; code = 0; stdout = '{"project":"p","posted":1,"outcomes":[{"thread_id":"T-a"}],"noop_counts":{}}' }
    $o = Invoke-PrEventAdvanceTick -Project 'p' -Heads @{ 'T-a' = 'msg-9' }
    Check 'posted count parsed' 1 $o.posted
    $c = $script:peCalls[0]
    $hfArg = $c.Arguments[[array]::IndexOf($c.Arguments, '--heads-json') + 1]
    Check 'argv = -m spirrow_mindwire.pr_event_advance --project p --sweep-config <path> --heads-json <file> --tail-cache <path>' `
        "-m|spirrow_mindwire.pr_event_advance|--project|p|--sweep-config|C:\cfg\sweep.json|--heads-json|$hfArg|--tail-cache|$(Join-Path $tailCacheDir 'p.json')" ($c.Arguments -join '|')
    Check 'the heads file carries the heads' 'msg-9' (($c.HeadsJson | ConvertFrom-Json).heads.'T-a')
    CheckTrue 'the heads file is removed after the call' (-not (Test-Path -LiteralPath $hfArg))
    Check 'bound = $PrEventAdvanceProbeTimeoutSeconds' 311 $c.TimeoutSeconds
    Check "label = 'pr-event-advance-p'" 'pr-event-advance-p' $c.Label
    CheckTrue 'a post is logged' (@($script:logLines | Where-Object { $_ -like 'pr-event-advance `[p`]: {*' }).Count -eq 1)
    $script:peCalls.Clear()
    $null = Invoke-PrEventAdvanceTick -Project 'p'
    Check 'no heads -> an empty heads file (every thread read in full)' '{}' $script:peCalls[0].HeadsJson
    $script:logLines.Clear()
    $script:peResult = @{ ok = $true; code = 0; stdout = '{"project":"p","posted":0,"outcomes":[],"noop_counts":{"not-relay-tail":3}}' }
    $null = Invoke-PrEventAdvanceTick -Project 'p'
    Check 'a quiet all-noop tick logs nothing' 0 $script:logLines.Count
    $script:peResult = @{ ok = $false; code = $null; stdout = ''; error = 'timeout' }
    Check 'probe not ok -> $null' $null (Invoke-PrEventAdvanceTick -Project 'p')
    $script:peResult = @{ ok = $true; code = 1; stdout = '{"project":"p","error":"listing failed"}' }
    $o = Invoke-PrEventAdvanceTick -Project 'p'
    Check 'exit 1 -> the error object is returned' 'listing failed' $o.error
    $script:peResult = @{ ok = $true; code = 0; stdout = 'not json' }
    Check 'no JSON -> $null' $null (Invoke-PrEventAdvanceTick -Project 'p')
    $script:peThrow = $true
    Check 'a throw inside -> $null, not an exception' $null (Invoke-PrEventAdvanceTick -Project 'p')
    $script:peThrow = $false

    Write-Host 'P2 — 1c tick: one call per tick, the cap logs its one line, failures return'
    Import-SweepFunction 'Invoke-AutoGateTick'
    # A real directory, not a literal drive path: Join-Path throws on a drive this host lacks, and
    # CI runs this file on Linux. The expected path below goes through the same Join-Path.
    $dataDir = $scratch
    $script:peCalls.Clear()
    $script:logLines.Clear()
    Check 'no project -> no probe' $null (Invoke-AutoGateTick -Projects @())
    Check 'no project -> no call' 0 $script:peCalls.Count
    $script:peResult = @{ ok = $true; code = 0; stdout = '{"status":"ran","fired":1}' }
    $o = Invoke-AutoGateTick -Projects @('p', 'q')
    Check 'fired parsed' 1 $o.fired
    Check 'argv names the state file and every project' ('-m|spirrow_mindwire.pr_event_advance.auto_gate|--projects|p,q|--sweep-config|C:\cfg\sweep.json|--state-file|' + (Join-Path $dataDir 'state\auto-gate-daily.json')) ($script:peCalls[0].Arguments -join '|')
    Check 'exactly one log line per pass' 1 $script:logLines.Count
    $script:logLines.Clear()
    $script:peResult = @{ ok = $true; code = 0; stdout = '{"status":"cap_reached","message":"auto-gate: daily cap reached (30/30), pass skipped"}' }
    $null = Invoke-AutoGateTick -Projects @('p')
    Check 'the cap logs exactly its fixed line' 'auto-gate: daily cap reached (30/30), pass skipped' ($script:logLines -join '|')
    $script:peResult = @{ ok = $false; code = $null; stdout = ''; error = 'timeout' }
    Check '1c probe not ok -> $null' $null (Invoke-AutoGateTick -Projects @('p'))
    $script:peResult = @{ ok = $true; code = 1; stdout = '{"error":"bad config"}' }
    Check '1c exit 1 -> the error object is returned' 'bad config' (Invoke-AutoGateTick -Projects @('p')).error
    $script:peThrow = $true
    Check '1c throw inside -> $null, not an exception' $null (Invoke-AutoGateTick -Projects @('p'))
    $script:peThrow = $false

    Write-Host 'T3 — the sweep calls the startup cleanup before reading the sweep list'
    $text = Get-Content -LiteralPath $sweepScript -Raw
    $iClean = $text.IndexOf("`n    Remove-StaleProbeInputFiles")
    $iSweep = $text.IndexOf('$candidates = Get-SweepCandidates -Path $sweepConfigPath')
    CheckTrue 'Remove-StaleProbeInputFiles is called in the run body before the sweep' ($iClean -gt 0 -and $iSweep -gt $iClean)
}
finally {
    Remove-Item -LiteralPath $scratch -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($script:failures -gt 0) {
    Write-Host "FAILED: $($script:failures) check(s)"
    exit 1
}
Write-Host 'All bounded-probe checks passed.'
exit 0
