# NOT RUN IN PR-b1 (#767): these fixtures need sync-repo.ps1's update marker and new verdicts, which
# move to PR-b2 (Bohr r8). .mindwire-gate does not call this file in PR-b1; PR-b2 adds it back.
#
# Launcher-level fixtures for the daemon deploy path (T-daemon-venv-editable-install-points-at-slot,
# r7 table msg-12538 / Einstein A11 msg-12539, PR-b scope 5 / Obj-1-5).
#
# Each fixture runs the real deploy/sync-repo.ps1 against a scratch origin + checkout + venv, and then
# asks the real Start-DaemonPython (the launcher the post-sync wrapper paths are to go through in
# PR-b2; in PR-b1 the production wrappers still launch with uv directly, so these fixtures exercise
# the intended integration path, not today's production wiring) to start the tick module. Daemon Python launches are counted by a sentinel: the fixture
# package's __init__.py appends one line to $env:MW_TEST_LAUNCH_LOG whenever it is really imported
# (the origin check uses find_spec and does not execute it). Launches are counted separately
# "during the sync" (sync-repo's own import check) and "after the sync" (Start-DaemonPython), and
# every expectation of the r7 table is asserted on each count:
#
#   (i)   fetch fails, HEAD=B, record=A    -> failed; 0 during; 0 after; no pycache\A, no pycache\B; record A
#   (ii)  local ahead (blocked), HEAD=B, record=A -> blocked; same as (i)
#   (iii) ff to B, then the real import fails (empty pycache at start)
#                                         -> failed; >=1 during; 0 after; record A; pycache\A not written
#                                            (pycache\B may exist: it is the checked B's own cache)
#   (iv)  first run (no record), sync failed with no Python start -> same as (i); no record created
#
# The wrapper's operator notification is not driven here (it needs the whole tick); the notice
# inputs it is built from are asserted instead: the non-happy sync verdict with its reason, and the
# launcher's refusal status with its check reason.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$syncScript = Join-Path $repoRoot "deploy/sync-repo.ps1"

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} — expected '{1}', got '{2}'" -f $Name, $Expected, $Actual) }
}
function CheckTrue {
    param([string]$Name, [bool]$Cond, [string]$Detail = '')
    if ($Cond) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} {1}" -f $Name, $Detail) }
}
function Invoke-Fixture-Git {
    param([string]$Dir, [string[]]$GitArgs)
    $out = & git -C $Dir -c user.email='test@example.com' -c user.name='test' @GitArgs 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($GitArgs -join ' ') failed in ${Dir}: $out" }
    return (($out | ForEach-Object { "$_" }) -join "`n").Trim()
}
function Write-Utf8 {
    param([string]$Path, [string]$Text)
    $d = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

. (Join-Path $repoRoot "deploy/DaemonPython.ps1")
$basePython = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $basePython) { $basePython = Get-Command python3 -ErrorAction Stop }

$root = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-launchfx-" + [guid]::NewGuid().ToString('N'))
$script:uvStub = Join-Path $root "uv-stub.ps1"
$script:procList = Join-Path $root "processes.json"
$script:mutexName = "mindwire-test-" + [guid]::NewGuid().ToString('N')
$env:MW_TEST_LAUNCH_LOG = Join-Path $root "launches.log"

# Sentinel: one line per real import of the fixture package.
$initPy = "import os`nwith open(os.environ['MW_TEST_LAUNCH_LOG'], 'a', encoding='utf-8') as f:`n    f.write('x\n')`n"

function Get-Launches {
    if (-not (Test-Path -LiteralPath $env:MW_TEST_LAUNCH_LOG)) { return 0 }
    return @(Get-Content -LiteralPath $env:MW_TEST_LAUNCH_LOG -Encoding utf8 | Where-Object { $_ }).Count
}

# A fresh origin (commit A) + clone + venv + data dir for one fixture.
function New-Fixture {
    param([string]$Name)
    $fx = [pscustomobject]@{
        Origin = Join-Path $root "$Name-origin"; Work = Join-Path $root "$Name-work"; Data = Join-Path $root "$Name-data"
        Layout = $null; A = $null
    }
    New-Item -ItemType Directory -Path $fx.Origin -Force | Out-Null
    $null = Invoke-Fixture-Git $fx.Origin @('init', '--quiet', '-b', 'main')
    Write-Utf8 (Join-Path $fx.Origin ".gitignore") ".venv/`n__pycache__/`n"
    Write-Utf8 (Join-Path $fx.Origin "src/spirrow_mindwire/__init__.py") $initPy
    Write-Utf8 (Join-Path $fx.Origin "src/spirrow_mindwire/loop_runner.py") "OK = 1`n"
    Write-Utf8 (Join-Path $fx.Origin "src/spirrow_mindwire/decision_request/__init__.py") ""
    Write-Utf8 (Join-Path $fx.Origin "src/spirrow_mindwire/decision_request/cli.py") "OK = 1`n"
    $null = Invoke-Fixture-Git $fx.Origin @('add', '-A')
    $null = Invoke-Fixture-Git $fx.Origin @('commit', '--quiet', '-m', 'A')
    $fx.A = Invoke-Fixture-Git $fx.Origin @('rev-parse', 'HEAD')
    $null = & git clone --quiet $fx.Origin $fx.Work 2>&1
    if ($LASTEXITCODE -ne 0) { throw "clone failed" }
    New-Item -ItemType Directory -Path (Join-Path $fx.Work "deploy") -Force | Out-Null
    Copy-Item -LiteralPath $syncScript -Destination (Join-Path $fx.Work "deploy/sync-repo.ps1") -Force
    Copy-Item -LiteralPath (Join-Path $repoRoot "deploy/DaemonPython.ps1") -Destination (Join-Path $fx.Work "deploy/DaemonPython.ps1") -Force
    & $basePython.Source -m venv --without-pip (Join-Path $fx.Work ".venv")
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
    $fx.Layout = Get-DaemonLayout -CheckoutRoot $fx.Work -DataDir $fx.Data
    Write-Utf8 (Join-Path $fx.Layout.SitePackages $DaemonEditablePthName) ($fx.Layout.Src + "`n")
    return $fx
}

function Invoke-Sync {
    param($Fx)
    $raw = & pwsh -NoProfile -File (Join-Path $Fx.Work "deploy/sync-repo.ps1") `
        -StatePath (Join-Path $Fx.Data "state/venv-sync.json") -Uv $script:uvStub -DataDir $Fx.Data `
        -MutexName $script:mutexName -ProcessListPath $script:procList -LockTimeoutMs 2000 2>&1
    $json = $raw | ForEach-Object { "$_" } | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1
    if (-not $json) { throw "sync-repo.ps1 produced no JSON. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')" }
    return ($json | ConvertFrom-Json)
}

# The post-sync launch as PR-b2 wires it (not yet what production wrappers do in PR-b1).
function Invoke-PostSyncLaunch {
    param($Fx)
    $r = Start-DaemonPython -Layout $Fx.Layout -Arguments @('-m', 'spirrow_mindwire.loop_runner') `
        -MutexName $script:mutexName -Lister { @() } -LockTimeoutMs 2000 -VisibleTimeoutSeconds 30
    if ($null -ne $r.Process) {
        $null = $r.Process.WaitForExit(30000)
        try { $null = $r.StdoutTask.Wait(5000); $null = $r.StderrTask.Wait(5000) } catch { }
        $r.Process.Dispose()
    }
    return $r
}

function Get-Recorded { param($Fx) return (Get-DeployedSha -Layout $Fx.Layout) }
function Test-Pycache { param($Fx, [string]$Sha) return (Test-Path -LiteralPath (Join-Path $Fx.Layout.PycacheRoot $Sha)) }
function Clear-Pycache { param($Fx) if (Test-Path -LiteralPath $Fx.Layout.PycacheRoot) { Remove-Item -LiteralPath $Fx.Layout.PycacheRoot -Recurse -Force } }

# Records A through a real sync (the "record=A" precondition), then empties the per-SHA pycache.
function Set-RecordA {
    param($Fx)
    $v = Invoke-Sync $Fx
    if ($v.status -ne 'current' -or (Get-Recorded $Fx) -cne $Fx.A) { throw "precondition: record A failed ($($v.status): $($v.reason))" }
    Clear-Pycache $Fx
}

function Assert-NoLaunchFixture {
    param([string]$Tag, $Fx, $Verdict, [int]$During, $Launch, [int]$After, [AllowNull()][string]$B, [AllowNull()][string]$ExpectRecord)
    Check "$Tag during the sync: 0 daemon Python launches" 0 $During
    Check "$Tag after the sync: 0 daemon Python launches" 0 $After
    Check "$Tag after the sync: launcher refused" 'not-ready' $Launch.Status
    CheckTrue "$Tag notice input: launcher reason present" ([bool]"$($Launch.Check.Reason)") "$($Launch.Check | ConvertTo-Json -Compress)"
    CheckTrue "$Tag notice input: verdict reason present" ([bool]"$($Verdict.reason)")
    Check "$Tag no pycache\A" $false (Test-Pycache $Fx $Fx.A)
    if ($B) { Check "$Tag no pycache\B" $false (Test-Pycache $Fx $B) }
    Check "$Tag record" "$ExpectRecord" "$(Get-Recorded $Fx)"
}

try {
    New-Item -ItemType Directory -Path $root -Force | Out-Null
    Set-Content -LiteralPath $script:uvStub -Encoding utf8 -Value 'exit 0'
    Set-Content -LiteralPath $script:procList -Value '[]' -Encoding utf8

    Write-Host "launcher fixtures — positive control (the counter sees a real launch)"
    $fx = New-Fixture 'ctl'
    $before = Get-Launches
    $v = Invoke-Sync $fx
    Check "ctl: first sync at A -> current" 'current' $v.status
    CheckTrue "ctl: the sync's import check is counted as a launch during the sync" ((Get-Launches) -gt $before)
    $before = Get-Launches
    $r = Invoke-PostSyncLaunch $fx
    Check "ctl: post-sync launch started" 'started' $r.Status
    Check "ctl: one launch after the sync" 1 ((Get-Launches) - $before)
    Check "ctl: the launch used pycache\A" $true (Test-Pycache $fx $fx.A)

    Write-Host "launcher fixtures — (i) fetch fails, HEAD=B, record=A"
    $fx = New-Fixture 'i'
    Set-RecordA $fx
    Write-Utf8 (Join-Path $fx.Origin "file.txt") "B`n"
    $null = Invoke-Fixture-Git $fx.Origin @('add', '-A'); $null = Invoke-Fixture-Git $fx.Origin @('commit', '--quiet', '-m', 'B')
    $null = Invoke-Fixture-Git $fx.Work @('pull', '--quiet', '--ff-only')
    $B = Invoke-Fixture-Git $fx.Work @('rev-parse', 'HEAD')
    $null = Invoke-Fixture-Git $fx.Work @('remote', 'set-url', 'origin', (Join-Path $root 'does-not-exist'))
    $n0 = Get-Launches; $v = Invoke-Sync $fx; $during = (Get-Launches) - $n0
    Check "(i) verdict" 'failed' $v.status
    $n1 = Get-Launches; $r = Invoke-PostSyncLaunch $fx; $after = (Get-Launches) - $n1
    Assert-NoLaunchFixture '(i)' $fx $v $during $r $after $B $fx.A

    Write-Host "launcher fixtures — (ii) local ahead (blocked), HEAD=B, record=A"
    $fx = New-Fixture 'ii'
    Set-RecordA $fx
    Write-Utf8 (Join-Path $fx.Work "local.txt") "ahead`n"
    $null = Invoke-Fixture-Git $fx.Work @('add', '-A'); $null = Invoke-Fixture-Git $fx.Work @('commit', '--quiet', '-m', 'local B')
    $B = Invoke-Fixture-Git $fx.Work @('rev-parse', 'HEAD')
    $n0 = Get-Launches; $v = Invoke-Sync $fx; $during = (Get-Launches) - $n0
    Check "(ii) verdict" 'blocked' $v.status
    $n1 = Get-Launches; $r = Invoke-PostSyncLaunch $fx; $after = (Get-Launches) - $n1
    Assert-NoLaunchFixture '(ii)' $fx $v $during $r $after $B $fx.A

    Write-Host "launcher fixtures — (iii) ff to B, the real import fails (empty pycache at start)"
    $fx = New-Fixture 'iii'
    Set-RecordA $fx
    Write-Utf8 (Join-Path $fx.Origin "src/spirrow_mindwire/loop_runner.py") "raise ImportError('broken B')`n"
    $null = Invoke-Fixture-Git $fx.Origin @('add', '-A'); $null = Invoke-Fixture-Git $fx.Origin @('commit', '--quiet', '-m', 'B broken')
    $B = Invoke-Fixture-Git $fx.Origin @('rev-parse', 'HEAD')
    $n0 = Get-Launches; $v = Invoke-Sync $fx; $during = (Get-Launches) - $n0
    Check "(iii) verdict" 'failed' $v.status
    Check "(iii) HEAD moved to B" $B (Invoke-Fixture-Git $fx.Work @('rev-parse', 'HEAD'))
    CheckTrue "(iii) during the sync: the real import ran (>= 1 launch)" ($during -ge 1) "during=$during"
    CheckTrue "(iii) notice input: verdict reason present" ([bool]"$($v.reason)")
    $n1 = Get-Launches; $r = Invoke-PostSyncLaunch $fx; $after = (Get-Launches) - $n1
    Check "(iii) after the sync: 0 daemon Python launches" 0 $after
    CheckTrue "(iii) after the sync: launcher refused" ($r.Status -in @('update-marker-present', 'not-ready')) $r.Status
    Check "(iii) record stays A" $fx.A (Get-Recorded $fx)
    Check "(iii) pycache\A not written" $false (Test-Pycache $fx $fx.A)

    Write-Host "launcher fixtures — (iv) first run (no record), sync failed with no Python start"
    $fx = New-Fixture 'iv'
    $null = Invoke-Fixture-Git $fx.Work @('remote', 'set-url', 'origin', (Join-Path $root 'does-not-exist'))
    $n0 = Get-Launches; $v = Invoke-Sync $fx; $during = (Get-Launches) - $n0
    Check "(iv) verdict" 'failed' $v.status
    $n1 = Get-Launches; $r = Invoke-PostSyncLaunch $fx; $after = (Get-Launches) - $n1
    Assert-NoLaunchFixture '(iv)' $fx $v $during $r $after $null $null
    Check "(iv) no record file created" $false (Test-Path -LiteralPath $fx.Layout.DeployedShaPath)
}
finally {
    Remove-Item Env:MW_TEST_LAUNCH_LOG -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
}

Write-Host ""
if ($script:failures -gt 0) { Write-Host "launcher fixtures: $($script:failures) check(s) FAILED"; exit 1 }
Write-Host "launcher fixtures: all checks passed"
exit 0
