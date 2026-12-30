# Regression guard for deploy/DaemonPython.ps1 — what decides whether the daemon's Python may run.
#
# Thread: T-daemon-venv-editable-install-points-at-slot (design r14 msg-12553). Every wrong answer
# here is quiet: a check that passes when it should not lets the production conductor import a
# clone slot's unreviewed working tree; one that fails when it should not parks the whole loop.
#
# Fixtures are built from scratch in a temp directory: a git "daemon checkout" with a tiny
# `spirrow_mindwire` package, and a real venv made by `python -m venv --without-pip` whose editable
# `.pth` the test writes by hand. Code that must NOT run (a slot's package, an untracked
# sitecustomize.py, a planted package earlier on sys.path) writes a sentinel file when imported;
# the test checks the sentinel is absent.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$module = Join-Path $repoRoot "deploy/DaemonPython.ps1"
$parseErrors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($module, [ref]$null, [ref]$parseErrors)
if ($parseErrors) {
    $parseErrors | ForEach-Object { Write-Host "PARSE ERROR line $($_.Extent.StartLineNumber): $($_.Message)" }
    throw "deploy/DaemonPython.ps1 does not parse"
}
. $module

$script:failures = 0
function Check {
    param([string]$Name, $Expected, $Actual)
    if ($Expected -eq $Actual) { Write-Host ("  PASS  {0}" -f $Name) }
    else { $script:failures++; Write-Host ("  FAIL  {0} — expected '{1}', got '{2}'" -f $Name, $Expected, $Actual) }
}
function CheckTrue {
    param([string]$Name, [bool]$Actual, [string]$Detail = '')
    if ($Actual) { Write-Host ("  PASS  {0}" -f $Name); return }
    $script:failures++
    Write-Host ("  FAIL  {0}{1}" -f $Name, $(if ($Detail) { " — $Detail" } else { '' }))
}

function Invoke-Fixture-Git {
    param([string]$Dir, [string[]]$GitArgs)
    $out = & git -C $Dir -c user.email='test@example.com' -c user.name='test' -c core.autocrlf=false @GitArgs 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($GitArgs -join ' ') failed in ${Dir}: $out" }
    return (($out | ForEach-Object { "$_" }) -join "`n").Trim()
}

function Write-Utf8 {
    param([string]$Path, [string]$Text)
    $d = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

# A package body that records that it ran. Forward slashes: valid in a Python string on both OSes.
function Get-SentinelSource {
    param([string]$SentinelPath)
    $p = $SentinelPath -replace '\\', '/'
    return "open(r'$p', 'a').write('ran\n')`n"
}

$root = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-daemonpy-" + [guid]::NewGuid().ToString('N'))
$checkout = Join-Path $root "daemon"
$slot = Join-Path $root "slot"
$data = Join-Path $root "data"
$sentinels = Join-Path $root "sentinels"
$mutexName = "mindwire-test-" + [guid]::NewGuid().ToString('N')
New-Item -ItemType Directory -Path $checkout, $slot, $data, $sentinels -Force | Out-Null

function Get-Sentinel { param([string]$Name) return (Join-Path $sentinels $Name) }
function Test-Sentinel { param([string]$Name) return (Test-Path -LiteralPath (Get-Sentinel $Name)) }

try {
    # --- fixture: the daemon checkout ----------------------------------------------------------
    $null = Invoke-Fixture-Git $checkout @('init', '--quiet', '-b', 'main')
    Write-Utf8 (Join-Path $checkout ".gitignore") ".venv/`n__pycache__/`n*.ignored.py`n"
    Write-Utf8 (Join-Path $checkout "src/spirrow_mindwire/__init__.py") "VALUE = 'deployed'`n"
    $null = Invoke-Fixture-Git $checkout @('add', '-A')
    $null = Invoke-Fixture-Git $checkout @('commit', '--quiet', '-m', 'first')
    $sha = Invoke-Fixture-Git $checkout @('rev-parse', 'HEAD')

    # The slot's package: running it is the failure this whole module exists to prevent.
    Write-Utf8 (Join-Path $slot "src/spirrow_mindwire/__init__.py") (Get-SentinelSource (Get-Sentinel 'slot-ran'))

    # --- fixture: the daemon venv --------------------------------------------------------------
    $basePython = (Get-Command python -ErrorAction SilentlyContinue)
    if (-not $basePython) { $basePython = Get-Command python3 -ErrorAction Stop }
    & $basePython.Source -m venv --without-pip (Join-Path $checkout ".venv")
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
    $layout = Get-DaemonLayout -CheckoutRoot $checkout -DataDir $data
    $pth = Join-Path $layout.SitePackages $DaemonEditablePthName
    function Set-Pth { param([string]$Text) Write-Utf8 $pth $Text }
    Set-Pth ($layout.Src + "`n")

    Write-Host "Get-DaemonPythonArgs"
    $argv = Get-DaemonPythonArgs -Layout $layout -Sha $sha
    Check "args: -I first" '-I' $argv[0]
    Check "args: utf8 mode" 'utf8' $argv[2]
    Check "args: per-SHA pycache prefix" ('pycache_prefix=' + (Join-Path $layout.PycacheRoot $sha)) $argv[4]
    $threw = $false; try { $null = Get-DaemonPythonArgs -Layout $layout -Sha 'abc1234' } catch { $threw = $true }
    CheckTrue "args: a short SHA is refused" $threw

    Write-Host "Remove-DaemonVenvEnv"
    $savedPath = $env:PATH
    try {
        $env:VIRTUAL_ENV = $layout.Venv; $env:UV_PROJECT_ENVIRONMENT = $layout.Venv
        $env:PYTHONPATH = $slot; $env:PYTHONHOME = $root
        $sep = [System.IO.Path]::PathSeparator
        $venvBin = Split-Path -Parent $layout.Python
        $env:PATH = ($venvBin.ToUpperInvariant() + $sep + $root + $sep + $venvBin + [System.IO.Path]::DirectorySeparatorChar)
        Remove-DaemonVenvEnv -VenvRoot $layout.Venv
        foreach ($n in $DaemonVenvEnvVars) { CheckTrue "env: $n removed" (-not (Test-Path "Env:$n")) }
        Check "env: PATH keeps only non-venv entries" $root $env:PATH
    }
    finally { $env:PATH = $savedPath; foreach ($n in $DaemonVenvEnvVars) { Remove-Item "Env:$n" -ErrorAction SilentlyContinue } }

    Write-Host "static stage"
    Check "static: the daemon's own src passes" $true (Test-DaemonStaticPth -Layout $layout).Ok
    Set-Pth ((Join-Path $slot 'src') + "`n")
    $r = Test-DaemonStaticPth -Layout $layout
    Check "static: a .pth pointing at the slot stops" $false $r.Ok
    Set-Pth ($layout.Src + "`n" + (Join-Path $slot 'src') + "`n")
    Check "static: two lines (unknown format) stop" $false (Test-DaemonStaticPth -Layout $layout).Ok
    # A lone CR is a line break to Python: 'C:\daemon' CR '\src' must not pass as '<daemon>\src'.
    $cut = [Math]::Max(1, $layout.Src.Length - 4)
    Set-Pth ($layout.Src.Substring(0, $cut) + "`r" + $layout.Src.Substring($cut) + "`n")
    Check "static: a path split by a lone CR stops (gate r1 #4)" $false (Test-DaemonStaticPth -Layout $layout).Ok
    Set-Pth ($layout.Src + "`r`n")
    Check "static: the daemon's own src with CRLF passes" $true (Test-DaemonStaticPth -Layout $layout).Ok
    Set-Pth ($layout.Src + "`n")
    Set-Pth ("import os; os.system('x')`n")
    Check "static: an import line stops" $false (Test-DaemonStaticPth -Layout $layout).Ok
    Remove-Item -LiteralPath $pth
    Check "static: a missing .pth stops" $false (Test-DaemonStaticPth -Layout $layout).Ok
    Set-Pth ($layout.Src + "`n")
    $other = Join-Path $layout.SitePackages '__editable__.spirrow_mindwire-0.0.1.pth'
    Write-Utf8 $other ($layout.Src + "`n")
    Check "static: a second editable .pth for the package stops" $false (Test-DaemonStaticPth -Layout $layout).Ok
    Remove-Item -LiteralPath $other

    Write-Host "commit stage"
    Check "commit: HEAD == deployed, clean -> pass" $true (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $sha).Ok
    Check "commit: no deployed SHA -> stop" $false (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $null).Ok
    Check "commit: a different SHA -> stop" $false (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha ('0' * 40)).Ok
    Write-Utf8 (Join-Path $checkout "src/spirrow_mindwire/__init__.py") "VALUE = 'edited'`n"
    Check "commit: a tracked edit -> stop" $false (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $sha).Ok
    $null = Invoke-Fixture-Git $checkout @('checkout', '--', '.')
    foreach ($case in @(
            @{ n = 'an untracked .py'; f = 'src/spirrow_mindwire/extra.py' },
            @{ n = 'an ignored .py'; f = 'src/spirrow_mindwire/x.ignored.py' },
            @{ n = 'a source-less .pyc outside __pycache__'; f = 'src/spirrow_mindwire/extra.pyc' },
            @{ n = 'an untracked sitecustomize.py'; f = 'src/sitecustomize.py' })) {
        $f = Join-Path $checkout $case.f
        Write-Utf8 $f "x = 1`n"
        Check "commit: $($case.n) -> stop" $false (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $sha).Ok
        Remove-Item -LiteralPath $f
    }
    $cache = Join-Path $checkout 'src/spirrow_mindwire/__pycache__/__init__.cpython-312.pyc'
    Write-Utf8 $cache "junk"
    Check "commit: __pycache__ contents are not a reason to stop" $true (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $sha).Ok
    $null = Invoke-Fixture-Git $checkout @('switch', '--quiet', '-c', 'side')
    Check "commit: not on main -> stop" $false (Test-DaemonCheckoutClean -Layout $layout -ExpectedSha $sha).Ok
    $null = Invoke-Fixture-Git $checkout @('switch', '--quiet', 'main')
    $notRepo = Get-DaemonLayout -CheckoutRoot (Join-Path $root 'nowhere') -DataDir $data
    Check "commit: git failing (no repo) -> stop, never 'clean'" $false (Test-DaemonCheckoutClean -Layout $notRepo -ExpectedSha $sha).Ok

    Write-Host "full check (static -> commit -> origin)"
    $r = Test-DaemonImportReady -Layout $layout -ExpectedSha $sha
    CheckTrue "ready: clean deployed checkout passes" $r.Ok "$($r.Stage): $($r.Reason)"

    # An untracked sitecustomize.py would run at interpreter start-up; the commit stage must stop
    # before any Python starts.
    Write-Utf8 (Join-Path $checkout 'src/sitecustomize.py') (Get-SentinelSource (Get-Sentinel 'sitecustomize-ran'))
    $r = Test-DaemonImportReady -Layout $layout -ExpectedSha $sha
    Check "ready: untracked sitecustomize.py stops at the commit stage" 'commit' $r.Stage
    CheckTrue "ready: ...and it never ran" (-not (Test-Sentinel 'sitecustomize-ran'))
    Remove-Item -LiteralPath (Join-Path $checkout 'src/sitecustomize.py')

    # Slot .pth: stops at the static stage, the slot's package never runs.
    Set-Pth ((Join-Path $slot 'src') + "`n")
    $r = Test-DaemonImportReady -Layout $layout -ExpectedSha $sha
    Check "ready: slot .pth stops at the static stage" 'static' $r.Stage
    CheckTrue "ready: ...and the slot package never ran" (-not (Test-Sentinel 'slot-ran'))
    Set-Pth ($layout.Src + "`n")

    # A same-named package planted in site-packages wins over the .pth entry: origin stage stops,
    # without executing the planted package (find_spec does not import).
    $planted = Join-Path $layout.SitePackages 'spirrow_mindwire/__init__.py'
    Write-Utf8 $planted (Get-SentinelSource (Get-Sentinel 'planted-ran'))
    $r = Test-DaemonImportReady -Layout $layout -ExpectedSha $sha
    Check "ready: a planted site-packages package stops at the origin stage" 'origin' $r.Stage
    CheckTrue "ready: ...and the planted package never ran" (-not (Test-Sentinel 'planted-ran'))
    Remove-Item -LiteralPath (Split-Path -Parent $planted) -Recurse

    # PYTHONPATH / cwd pointing at the slot are ignored under -I.
    $env:PYTHONPATH = Join-Path $slot 'src'
    try {
        $r = Test-DaemonImportReady -Layout $layout -ExpectedSha $sha
        CheckTrue "ready: an inherited PYTHONPATH to the slot is ignored (-I)" $r.Ok "$($r.Stage): $($r.Reason)"
    }
    finally { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
    CheckTrue "ready: ...the slot package never ran" (-not (Test-Sentinel 'slot-ran'))

    Write-Host "records"
    Check "deployed-sha: absent -> null" $null (Get-DeployedSha -Layout $layout)
    Check "deployed-sha: head != target is not recorded" $false (Save-DeployedSha -Layout $layout -Head $sha -Target ('0' * 40))
    Check "deployed-sha: short values are not recorded" $false (Save-DeployedSha -Layout $layout -Head $sha.Substring(0, 7) -Target $sha.Substring(0, 7))
    Check "deployed-sha: two missing values are not 'equal'" $false (Save-DeployedSha -Layout $layout -Head $null -Target $null)
    Check "deployed-sha: head == target (40 hex) is recorded" $true (Save-DeployedSha -Layout $layout -Head $sha -Target $sha)
    Check "deployed-sha: read back" $sha (Get-DeployedSha -Layout $layout)
    Write-Utf8 $layout.DeployedShaPath "{not json"
    Check "deployed-sha: unreadable -> null" $null (Get-DeployedSha -Layout $layout)
    $null = Save-DeployedSha -Layout $layout -Head $sha -Target $sha

    Check "marker: absent" $false (Get-DaemonUpdateMarker -Layout $layout).Present
    Set-DaemonUpdateMarker -Layout $layout -Target $sha -Phase 'ff'
    $m = Get-DaemonUpdateMarker -Layout $layout
    CheckTrue "marker: written and readable" ($m.Present -and $m.Readable -and $m.Content.target -eq $sha -and $m.Content.pid -eq $PID)
    Write-Utf8 $layout.MarkerPath "{broken"
    $m = Get-DaemonUpdateMarker -Layout $layout
    CheckTrue "marker: a corrupt marker is still present (and unreadable)" ($m.Present -and -not $m.Readable)
    Clear-DaemonUpdateMarker -Layout $layout

    Write-Host "liveness"
    $venvExe = $layout.Python
    $rows = @(
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 11; ExecutablePath = $venvExe; CommandLine = 'x' },
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 12; ExecutablePath = 'C:\base\python.exe'; CommandLine = "python -X pycache_prefix=$($layout.PycacheRoot)\abc" },
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 13; ExecutablePath = 'C:\base\python.exe'; CommandLine = "python -m x --repo $($layout.Checkout)" },
        [pscustomobject]@{ Name = 'pythonw.exe'; ProcessId = 14; ExecutablePath = 'C:\other\pythonw.exe'; CommandLine = $null },
        [pscustomobject]@{ Name = 'python.exe'; ProcessId = 15; ExecutablePath = 'C:\other\python.exe'; CommandLine = 'python other.py' },
        [pscustomobject]@{ Name = 'git.exe'; ProcessId = 16; ExecutablePath = $null; CommandLine = $null })
    $l = Get-DaemonPythonLiveness -Layout $layout -Lister { $rows }.GetNewClosure()
    Check "liveness: daemon pids (venv exe, pycache marker, checkout path)" '11,12,13' (@($l.Daemon) -join ',')
    Check "liveness: a python whose command line is unreadable is 'unknown'" '14' (@($l.Unknown) -join ',')
    $l = Get-DaemonPythonLiveness -Layout $layout -Lister { throw 'access denied' }
    Check "liveness: a failed listing is not 'nothing alive'" $false $l.Ok

    Write-Host "lock"
    $ab = $false
    $m1 = Enter-DaemonCheckoutLock -TimeoutMs 1000 -Name $mutexName -Abandoned ([ref]$ab)
    CheckTrue "lock: acquired" ($null -ne $m1)
    Exit-DaemonCheckoutLock $m1
    # Another process holds it and dies without releasing: we get it, flagged abandoned.
    # Gate PR-b r2 #6: the holder signals once it owns the mutex; the test waits for that signal
    # (bounded) instead of assuming a fixed startup delay.
    $readyFile = Join-Path $root ('mutex-holder-' + [guid]::NewGuid().ToString('N') + '.ready')
    $holder = Start-Process pwsh -PassThru -ArgumentList @('-NoProfile', '-Command',
        "`$m = New-Object System.Threading.Mutex(`$false, '$mutexName'); `$null = `$m.WaitOne(); Set-Content -LiteralPath '$readyFile' -Value ok; Start-Sleep -Seconds 60")
    $swReady = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath $readyFile) -and $swReady.Elapsed.TotalSeconds -lt 60) { Start-Sleep -Milliseconds 100 }
    CheckTrue "lock fixture: the mutex holder signalled it owns the lock (within 60s)" (Test-Path -LiteralPath $readyFile)
    $busy = Enter-DaemonCheckoutLock -TimeoutMs 200 -Name $mutexName
    Check "lock: held elsewhere -> not acquired" $true ($null -eq $busy)
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'print(1)') -LockTimeoutMs 200 -MutexName $mutexName -Lister { @() }
    Check "start: lock held elsewhere -> lock-busy, nothing started" 'lock-busy' $sp.Status
    Stop-Process -Id $holder.Id -Force
    $null = $holder.WaitForExit(10000)
    $ab = $false
    $m2 = Enter-DaemonCheckoutLock -TimeoutMs 5000 -Name $mutexName -Abandoned ([ref]$ab)
    # Whether .NET reports the abandonment (AbandonedMutexException) or just grants the wait varies;
    # either way the lock is ours, and abandonment relaxes no other check (the flag is for the log).
    CheckTrue "lock: acquired after its holder died without releasing it" ($null -ne $m2)
    Exit-DaemonCheckoutLock $m2

    Write-Host "Start-DaemonPython"
    Set-DaemonUpdateMarker -Layout $layout -Target $sha -Phase 'ff'
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'print(1)') -MutexName $mutexName -Lister { @() }
    Check "start: update marker present -> nothing started" 'update-marker-present' $sp.Status
    Clear-DaemonUpdateMarker -Layout $layout

    Set-Pth ((Join-Path $slot 'src') + "`n")
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import spirrow_mindwire') -MutexName $mutexName -Lister { @() }
    Check "start: not ready -> nothing started" 'not-ready' $sp.Status
    CheckTrue "start: ...the slot package never ran" (-not (Test-Sentinel 'slot-ran'))
    Set-Pth ($layout.Src + "`n")

    # Immediate exit with more output than a pipe holds, and a lister that never sees the pid:
    # the lock is released because the process has exited, and the output is all there.
    $code = "import spirrow_mindwire, sys; sys.stdout.write('x' * 300000); sys.stderr.write('y' * 300000); print(spirrow_mindwire.VALUE)"
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', $code) -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 60
    Check "start: ready -> started" 'started' $sp.Status
    $null = $sp.Process.WaitForExit(60000)
    $null = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($sp.StdoutTask, $sp.StderrTask), 10000)
    Check "start: exit 0" 0 $sp.Process.ExitCode
    CheckTrue "start: deployed code ran" ($sp.StdoutTask.Result.TrimEnd().EndsWith('deployed'))
    Check "start: all stderr collected" 300000 $sp.StderrTask.Result.Length
    Check "start: the visibility wait did not time out" $false $sp.KillAttempted
    $lockFree = Enter-DaemonCheckoutLock -TimeoutMs 1000 -Name $mutexName
    CheckTrue "start: the lock is free afterwards" ($null -ne $lockFree)
    Exit-DaemonCheckoutLock $lockFree
    CheckTrue "start: the argv carries the shared args" ($sp.Argv[0] -eq '-I' -and ($sp.Argv -join ' ') -match 'pycache_prefix=')
    CheckTrue "start: .pyc went to the per-SHA prefix" (Test-Path -LiteralPath (Join-Path $layout.PycacheRoot $sha))

    # A stale __pycache__ inside the checkout (value B, same mtime/size as the source) is not read.
    $srcFile = Join-Path $checkout 'src/spirrow_mindwire/__init__.py'
    $fake = Join-Path $checkout 'src/spirrow_mindwire/__pycache__'
    $bc = "import importlib.util, py_compile, sys, os, shutil; s = r'$($srcFile -replace '\\','/')'; " +
        "t = os.path.join(os.path.dirname(s), 'fake_src.py'); open(t, 'wb').write(open(s, 'rb').read().replace(b'deployed', b'BBBBBBBB')); " +
        "st = os.stat(s); os.utime(t, (st.st_atime, st.st_mtime)); " +
        "out = importlib.util.cache_from_source(s); py_compile.compile(t, cfile=out); os.remove(t); print(out)"
    $fakeOut = & $basePython.Source -c $bc
    $fakeCode = $LASTEXITCODE
    Check "fixture: the fake-cache compile exited 0" 0 $fakeCode
    $fakePyc = "$fakeOut".Trim()
    CheckTrue "fixture: the fake .pyc exists at the cache path the compiler printed" ($fakePyc -and (Test-Path -LiteralPath $fakePyc -PathType Leaf)) $fakePyc
    # An ordinary interpreter (no -B, no pycache prefix) does read the fake value, so the next check
    # is a real regression test of the isolation and not of a missing fixture (gate r1 #9).
    $plain = & $basePython.Source -c "import sys; sys.path.insert(0, r'$((Join-Path $checkout 'src') -replace '\\','/')'); import spirrow_mindwire; print(spirrow_mindwire.VALUE)"
    Check "fixture: an ordinary interpreter reads the stale value" 'BBBBBBBB' "$plain".Trim()
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import spirrow_mindwire; print(spirrow_mindwire.VALUE)') -MutexName $mutexName -Lister { @() }
    $null = $sp.Process.WaitForExit(60000); $null = $sp.StdoutTask.Wait(10000)
    Check "start: a stale in-checkout .pyc is never read" 'deployed' $sp.StdoutTask.Result.Trim()
    Remove-Item -LiteralPath $fake -Recurse

    # Alive but never visible: the lock stays held while we wait, the output keeps flowing, and the
    # wait is bounded.
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', "import sys, time; sys.stdout.write('z' * 300000); sys.stdout.flush(); time.sleep(30)") `
        -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 3
    Check "start: invisible live process -> still 'started'" 'started' $sp.Status
    CheckTrue "start: ...the lock was held while waiting" $sp.LockHeldWaiting
    CheckTrue "start: ...and the bounded wait tried to kill it" $sp.KillAttempted
    CheckTrue "timeout: ...its exit was confirmed" $sp.KillConfirmed
    CheckTrue "timeout: ...and the child really is gone" $sp.Process.HasExited
    Check "timeout: ...no marker on a confirmed kill" $false (Get-DaemonUpdateMarker -Layout $layout).Present
    $null = $sp.StdoutTask.Wait(10000)
    Check "start: ...its output was collected meanwhile" 300000 $sp.StdoutTask.Result.Length

    # Unconfirmed kill, marker persisted: status kill-unconfirmed, the marker is on disk, and the next
    # launch refuses (gate r2 #1-#3). The Terminator seam leaves the child alive and says "unconfirmed".
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import time; time.sleep(60)') `
        -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 1 -Terminator { param($p) $false }
    Check "timeout: unconfirmed kill + marker written -> 'kill-unconfirmed'" 'kill-unconfirmed' $sp.Status
    CheckTrue "timeout: ...the kill was attempted" $sp.KillAttempted
    Check "timeout: ...but not confirmed" $false $sp.KillConfirmed
    CheckTrue "timeout: ...MarkerWritten reports the real outcome" $sp.MarkerWritten
    CheckTrue "timeout: ...the child is still alive and handed to the caller" (-not $sp.Process.HasExited)
    $mk = Get-DaemonUpdateMarker -Layout $layout
    CheckTrue "timeout: ...the marker is on disk" $mk.Present
    $sp2 = Start-DaemonPython -Layout $layout -Arguments @('-c', 'print(1)') -MutexName $mutexName -Lister { @() }
    Check "timeout: ...and the next launch refuses" 'update-marker-present' $sp2.Status
    try { $sp.Process.Kill($true); $null = $sp.Process.WaitForExit(10000) } catch { }
    Clear-DaemonUpdateMarker -Layout $layout

    # Unconfirmed kill, the writer leaves an unreadable marker without throwing: not reported as a
    # verified write (gate r3 #1); the lock is kept and the write retried until the child exits.
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import time; time.sleep(3)') `
        -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 1 -Terminator { param($p) $false } `
        -MarkerWriter { param($l) [System.IO.File]::WriteAllText($l.MarkerPath, '{not json') } -RetryIntervalMs 200
    Check "timeout: unreadable marker -> MarkerWritten is false" $false $sp.MarkerWritten
    CheckTrue "timeout: ...MarkerError says unreadable" ("$($sp.MarkerError)" -like '*unreadable*') "$($sp.MarkerError)"
    Check "timeout: ...status is not kill-unconfirmed" 'started' $sp.Status
    Clear-DaemonUpdateMarker -Layout $layout
    # Readable marker with the wrong phase is not a verified write either.
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import time; time.sleep(3)') `
        -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 1 -Terminator { param($p) $false } `
        -MarkerWriter { param($l) Set-DaemonUpdateMarker -Layout $l -Phase 'something-else' } -RetryIntervalMs 200
    Check "timeout: wrong-phase marker -> MarkerWritten is false" $false $sp.MarkerWritten
    CheckTrue "timeout: ...MarkerError names the phase" ("$($sp.MarkerError)" -like '*something-else*') "$($sp.MarkerError)"
    Clear-DaemonUpdateMarker -Layout $layout

    # Unconfirmed kill, marker write fails: the lock is NOT released until the child exits on its own
    # (it sleeps ~5s); no marker, MarkerWritten false with the error, and a confirmed exit at the end.
    $probe = @{ During = $null; Calls = 0; ProbedAtCall = 0 }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import time; time.sleep(5)') `
        -MutexName $mutexName -Lister { @() } -VisibleTimeoutSeconds 1 -Terminator { param($p) $false } `
        -MarkerWriter {
            param($l)
            # The first call throws straight away, so the launcher has already caught one failed
            # write. On the second call (the retry, after that failure) a SEPARATE process tries a
            # bounded acquisition; it must fail (gate r3 #2, r4 #1). Probe once only.
            $probe.Calls++
            if ($probe.Calls -ge 2 -and $null -eq $probe.During) {
                $probe.ProbedAtCall = $probe.Calls
                $probe.During = & pwsh -NoProfile -Command "`$m = New-Object System.Threading.Mutex(`$false, '$mutexName'); try { if (`$m.WaitOne(500)) { 'acquired'; `$m.ReleaseMutex() } else { 'busy' } } catch [System.Threading.AbandonedMutexException] { 'acquired' }"
            }
            throw 'disk full (test)'
        }.GetNewClosure() -RetryIntervalMs 200
    $sw.Stop()
    Check "timeout: ...the probe ran on the retry, after a write had already failed" 2 $probe.ProbedAtCall
    Check "timeout: marker write failed -> another process cannot take the mutex during the retry" 'busy' "$($probe.During)".Trim()
    $probeAfter = & pwsh -NoProfile -Command "`$m = New-Object System.Threading.Mutex(`$false, '$mutexName'); try { if (`$m.WaitOne(5000)) { 'acquired'; `$m.ReleaseMutex() } else { 'busy' } } catch [System.Threading.AbandonedMutexException] { 'acquired' }"
    Check "timeout: ...and can take it once the launcher returned" 'acquired' "$probeAfter".Trim()
    CheckTrue "timeout: marker write failed -> the lock was kept until the child exited" ($sw.Elapsed.TotalSeconds -ge 4 -and $sp.Process.HasExited) "$($sw.Elapsed.TotalSeconds)s"
    Check "timeout: ...status is 'started' (the child is gone)" 'started' $sp.Status
    Check "timeout: ...MarkerWritten is false" $false $sp.MarkerWritten
    CheckTrue "timeout: ...MarkerError says why" ("$($sp.MarkerError)" -like '*disk full*') "$($sp.MarkerError)"
    CheckTrue "timeout: ...the exit was confirmed" $sp.KillConfirmed
    Check "timeout: ...and no marker was left" $false (Get-DaemonUpdateMarker -Layout $layout).Present

    # Visible: the lister reports the started pid as a daemon python -> lock released at once.
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'import time; time.sleep(20)') -MutexName $mutexName -VisibleTimeoutSeconds 15 `
        -Lister { Get-Process -Name python* -ErrorAction SilentlyContinue | ForEach-Object { [pscustomobject]@{ Name = 'python.exe'; ProcessId = $_.Id; ExecutablePath = $null; CommandLine = "x -X pycache_prefix=$($layout.PycacheRoot)" } } }.GetNewClosure()
    $sw.Stop()
    CheckTrue "start: a visible process releases the lock without waiting for its exit" ($sw.Elapsed.TotalSeconds -lt 15 -and -not $sp.KillAttempted) "$($sw.Elapsed.TotalSeconds)s"
    try { $sp.Process.Kill($true) } catch { }

    Write-Host "Invoke-DaemonPythonBounded"
    $noList = { @() }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import sys; d = sys.stdin.buffer.read(); sys.stdout.buffer.write(b"<" + d + b">"); sys.stderr.write("e")') `
        -TimeoutSeconds 60 -MutexName $mutexName -Lister $noList -StdinBytes $utf8.GetBytes('abc日本')
    Check "bounded: ran to completion" $true $r.ok
    Check "bounded: stdin delivered whole, as UTF-8, after the readers started" '<abc日本>' $r.stdout
    Check "bounded: stderr collected" 'e' $r.stderr
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import sys; sys.exit(4)') -TimeoutSeconds 60 -MutexName $mutexName -Lister $noList
    Check "bounded: exit code passes through" 4 $r.code
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import time; time.sleep(60)') -TimeoutSeconds 3 -MutexName $mutexName -Lister $noList
    Check "bounded: a hung process times out" $true $r.timedOut
    Check "bounded: the kill is confirmed" $true $r.killConfirmed
    Check "bounded: a clean timeout kill -> cleanup confirmed (gate PR-b r2 #3)" $true $r.cleanupConfirmed
    # Gate PR-b r2 #3 / Einstein msg-14657 advisory 2: the decision itself, all four rows.
    Check "cleanup decision: root exit confirmed, streams closed -> confirmed" $true (Get-DaemonTimeoutCleanupConfirmed -KillConfirmed $true -StreamsClosed $true)
    Check "cleanup decision: root exit confirmed, a stream open -> unconfirmed" $false (Get-DaemonTimeoutCleanupConfirmed -KillConfirmed $true -StreamsClosed $false)
    Check "cleanup decision: root exit NOT confirmed, streams closed -> unconfirmed" $false (Get-DaemonTimeoutCleanupConfirmed -KillConfirmed $false -StreamsClosed $true)
    Check "cleanup decision: neither -> unconfirmed" $false (Get-DaemonTimeoutCleanupConfirmed -KillConfirmed $false -StreamsClosed $false)
    CheckTrue "bounded: timeout text claims root exit only, not a tree kill (gate PR-b r1 #5)" (("$($r.error)" -like '*root process exit confirmed*') -and ("$($r.error)" -notlike '*tree killed*')) $r.error
    # Gate PR-b r1 #8: output flushed before the hang is kept after the timeout kill.
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import sys, time; sys.stdout.write("before-hang"); sys.stdout.flush(); sys.stderr.write("diag"); sys.stderr.flush(); time.sleep(60)') `
        -TimeoutSeconds 3 -MutexName $mutexName -Lister $noList
    Check "bounded: timed-out run keeps flushed stdout" 'True|before-hang' "$($r.timedOut)|$($r.stdout)"
    Check "bounded: timed-out run keeps flushed stderr" 'diag' $r.stderr
    # Gate PR-b r1 #1: a child that never reads stdin, given far more than a pipe holds, is bounded
    # by the timeout; the write does not block the call.
    $swIn = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import time; time.sleep(60)') `
        -TimeoutSeconds 3 -MutexName $mutexName -Lister $noList -StdinBytes (New-Object byte[] (4MB))
    $swIn.Stop()
    Check "bounded: unread stdin -> timed out" $true $r.timedOut
    CheckTrue "bounded: unread stdin -> returns within the bound plus grace (< 20s)" ($swIn.Elapsed.TotalSeconds -lt 20) "$($swIn.Elapsed.TotalSeconds)s"
    # Gate PR-b r1 #4: a grandchild inheriting stdout outlives the root. The helper supervises the
    # root only, so the result must say cleanup is unconfirmed and not be ok.
    $gpidFile = Join-Path $root 'grandchild.pid'
    $gcode = 'import subprocess, sys; p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=sys.stdout.fileno(), stderr=sys.stderr.fileno()); open(sys.argv[1], "w").write(str(p.pid))'
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', $gcode, $gpidFile) -TimeoutSeconds 20 -KillGraceMs 1000 -MutexName $mutexName -Lister $noList
    Check "bounded: inherited pipe -> not ok, cleanup unconfirmed" 'False|False' "$($r.ok)|$($r.cleanupConfirmed)"
    CheckTrue "bounded: inherited pipe -> error does not claim a kill" (("$($r.error)" -like '*NOT killed*')) $r.error
    if (Test-Path -LiteralPath $gpidFile) { try { Stop-Process -Id ([int](Get-Content -LiteralPath $gpidFile -Raw)) -Force -ErrorAction SilentlyContinue } catch { } }
    # Gate PR-b r2 #3: the same inherited pipe on the TIMEOUT path. The root hangs and is killed
    # (root exit confirmed), but an ORPHANED descendant keeps the pipe, so cleanup is not confirmed.
    # The descendant's own parent exits at once, so it is outside the root's process tree and the
    # tree kill (`Kill($true)`, which on Linux follows parent links) does not reach it.
    $gpidFile2 = Join-Path $root 'grandchild2.pid'
    $gcode2 = 'import subprocess, sys, time; mid = "import subprocess, sys; p = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(30)\"], stdout=sys.stdout.fileno(), stderr=sys.stderr.fileno()); open(sys.argv[1], \"w\").write(str(p.pid))"; subprocess.run([sys.executable, "-c", mid, sys.argv[1]], stdout=sys.stdout.fileno(), stderr=sys.stderr.fileno()); time.sleep(60)'
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', $gcode2, $gpidFile2) -TimeoutSeconds 5 -KillGraceMs 1000 -MutexName $mutexName -Lister $noList
    Check "bounded: timeout with an inherited pipe -> cleanup unconfirmed" 'True|True|False' "$($r.timedOut)|$($r.killConfirmed)|$($r.cleanupConfirmed)"
    CheckTrue "bounded: timeout with an inherited pipe -> error says NOT killed" (("$($r.error)" -like '*NOT killed*')) $r.error
    if (Test-Path -LiteralPath $gpidFile2) { try { Stop-Process -Id ([int](Get-Content -LiteralPath $gpidFile2 -Raw)) -Force -ErrorAction SilentlyContinue } catch { } }
    # Gate PR-b r1 #3: a child that closes stdin before reading its input and exits 0 with output
    # did not get its input, so the run is not ok. 4 MiB is far above any pipe buffer, so the write
    # is still in progress when the child closes its end.
    $big = New-Object byte[] (4MB)
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'import os, sys, time; os.close(0); time.sleep(1); sys.stdout.write("{}")') `
        -TimeoutSeconds 60 -MutexName $mutexName -Lister $noList -StdinBytes $big
    Check "bounded: stdin delivery failed -> not ok, though exit 0" 'False|0' "$($r.ok)|$($r.code)"
    CheckTrue "bounded: stdin delivery failed -> error says so" ("$($r.error)" -like 'stdin write failed*') $r.error
    Set-DaemonUpdateMarker -Layout $layout -Target $sha -Phase 'deps'
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'pass') -TimeoutSeconds 30 -MutexName $mutexName -Lister $noList
    Check "bounded: the update marker refuses (nothing started)" 'update-marker-present|False|' "$($r.status)|$($r.ok)|$($r.pid)"
    CheckTrue "bounded: the refusal says why" ($r.error -like '*Update marker recovery*') $r.error
    Clear-DaemonUpdateMarker -Layout $layout

    Write-Host "deadline: one bound through startup (gate PR-b r1 #2)"
    $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'pass') -MutexName $mutexName -Lister $noList -DeadlineUtc ([DateTime]::UtcNow.AddSeconds(-1))
    Check "deadline: already passed -> deadline-expired, nothing started" 'deadline-expired|True' "$($sp.Status)|$($null -eq $sp.Process)"
    # Gate PR-b r2 #6: the holder signals once it owns the mutex; the test waits for that signal
    # (bounded) instead of assuming a fixed startup delay.
    $readyFile = Join-Path $root ('mutex-holder-' + [guid]::NewGuid().ToString('N') + '.ready')
    $holder = Start-Process pwsh -PassThru -ArgumentList @('-NoProfile', '-Command',
        "`$m = New-Object System.Threading.Mutex(`$false, '$mutexName'); `$null = `$m.WaitOne(); Set-Content -LiteralPath '$readyFile' -Value ok; Start-Sleep -Seconds 60")
    $swReady = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath $readyFile) -and $swReady.Elapsed.TotalSeconds -lt 60) { Start-Sleep -Milliseconds 100 }
    CheckTrue "lock fixture: the mutex holder signalled it owns the lock (within 60s)" (Test-Path -LiteralPath $readyFile)
    $swD = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-DaemonPythonBounded -Layout $layout -Arguments @('-c', 'pass') -TimeoutSeconds 2 -LockTimeoutMs 30000 -MutexName $mutexName -Lister $noList
    $swD.Stop()
    Stop-Process -Id $holder.Id -Force
    $null = $holder.WaitForExit(10000)
    Check "deadline: a 2s bound with the lock held elsewhere -> deadline-expired, timed out, not ok" 'deadline-expired|True|False' "$($r.status)|$($r.timedOut)|$($r.ok)"
    CheckTrue "deadline: ...returns within the bound, not the 30s lock timeout (< 10s)" ($swD.Elapsed.TotalSeconds -lt 10) "$($swD.Elapsed.TotalSeconds)s"
    # Gate PR-b r2 #2: the deadline runs out DURING readiness and the check then fails. The result is
    # deadline-expired, not not-ready, and the origin stage was offered no more than the remainder.
    $realReady = (Get-Item function:Test-DaemonImportReady).ScriptBlock
    $script:seenOriginMs = $null
    function Test-DaemonImportReady { param($Layout, $ExpectedSha, $OriginTimeoutSeconds, $OriginTimeoutMs)
        $script:seenOriginMs = $OriginTimeoutMs; Start-Sleep -Milliseconds 800
        return New-DaemonCheck $false 'origin' 'origin probe failed: timed out' }
    try {
        $sp = Start-DaemonPython -Layout $layout -Arguments @('-c', 'pass') -MutexName $mutexName -Lister $noList -DeadlineUtc ([DateTime]::UtcNow.AddMilliseconds(400))
    }
    finally { Set-Item function:Test-DaemonImportReady -Value $realReady }
    Check "deadline: expiry during readiness -> deadline-expired (not not-ready), nothing started" 'deadline-expired|True' "$($sp.Status)|$($null -eq $sp.Process)"
    CheckTrue "deadline: expiry during readiness -> origin offered at most the remainder (<= 400ms, not 1s)" ($null -ne $script:seenOriginMs -and $script:seenOriginMs -le 400) "$($script:seenOriginMs)"
    # Gate PR-b r3 #1: the REAL readiness orchestration, with successful static and checkout checks
    # that are slow enough to use up the deadline. The origin probe recomputes its allowance at its
    # own spawn, so it refuses to start Python at all.
    $fakeSha = 'a' * 40
    $spawnMark = Join-Path $root 'origin-spawned.txt'
    $realStatic = (Get-Item function:Test-DaemonStaticPth).ScriptBlock
    $realClean = (Get-Item function:Test-DaemonCheckoutClean).ScriptBlock
    $realOrigin = (Get-Item function:Test-DaemonOrigin).ScriptBlock
    function Test-DaemonStaticPth { param($Layout) Start-Sleep -Milliseconds 500; return New-DaemonCheck $true 'static' }
    function Test-DaemonCheckoutClean { param($Layout, $ExpectedSha) return New-DaemonCheck $true 'checkout' }
    try {
        $rc = Test-DaemonImportReady -Layout $layout -ExpectedSha $fakeSha -OriginTimeoutSeconds 120 -OriginTimeoutMs 300 -DeadlineUtc ([DateTime]::UtcNow.AddMilliseconds(300))
    }
    finally {
        Set-Item function:Test-DaemonStaticPth -Value $realStatic
        Set-Item function:Test-DaemonCheckoutClean -Value $realClean
        Set-Item function:Test-DaemonOrigin -Value $realOrigin
    }
    Check "readiness: deadline used up by slow pre-origin checks -> origin check fails" 'False|origin' "$($rc.Ok)|$($rc.Stage)"
    CheckTrue "readiness: ...the origin probe was not started" ("$($rc.Reason)" -like '*nothing was started*') $rc.Reason
    # The captured helper itself: a deadline already passed starts nothing.
    $r = Invoke-DaemonProcessCaptured -FilePath $layout.Python -Arguments @('-c', "open(r'$spawnMark', 'w').write('x')") -TimeoutMs 5000 -DeadlineUtc ([DateTime]::UtcNow.AddMilliseconds(-1))
    Check "captured: deadline passed before the spawn -> not ok, timed out, nothing started" 'False|True|False' "$($r.Ok)|$($r.TimedOut)|$(Test-Path -LiteralPath $spawnMark)"
    # Timeout smoke test: a 1500ms bound on a 30s sleep times out and returns. Ordinary setup is far
    # shorter than the slack, so this does not by itself detect a wait that ignores setup time; the
    # remainder arithmetic is pinned by the "captured remaining" checks below (gate PR-b r4 #3).
    $swW = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-DaemonProcessCaptured -FilePath $layout.Python -Arguments @('-c', 'import time; time.sleep(30)') -TimeoutMs 1500 -DeadlineUtc ([DateTime]::UtcNow.AddMilliseconds(1500))
    $swW.Stop()
    Check "captured: deadline during the wait -> timed out" $true $r.TimedOut
    CheckTrue "captured: ...returns within the deadline plus slack (< 3s)" ($swW.Elapsed.TotalSeconds -lt 3) "$($swW.Elapsed.TotalSeconds)s"
    # Gate PR-b r3 #2: the root prints a valid line and exits 0, but an orphaned descendant keeps
    # stderr open. The capture is a failure with an explicit stream timeout, and the completed
    # stdout is still kept.
    $gpidFile3 = Join-Path $root 'grandchild3.pid'
    $gcode3 = 'import subprocess, sys; p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.DEVNULL, stderr=sys.stderr.fileno()); open(sys.argv[1], "w").write(str(p.pid)); print("ORIGIN=ok", flush=True); sys.stdout.close()'
    $r = Invoke-DaemonProcessCaptured -FilePath $layout.Python -Arguments @('-c', $gcode3, $gpidFile3) -TimeoutMs 4000
    if (Test-Path -LiteralPath $gpidFile3) { try { Stop-Process -Id ([int](Get-Content -LiteralPath $gpidFile3 -Raw)) -Force -ErrorAction SilentlyContinue } catch { } }
    Check "captured: root exits 0, inherited pipe -> not ok, stream timeout, not a root timeout" 'False|True|False|0' "$($r.Ok)|$($r.StreamTimedOut)|$($r.TimedOut)|$($r.Code)"
    CheckTrue "captured: ...completed stdout is kept" ("$($r.Stdout)" -like '*ORIGIN=ok*') $r.Stdout
    # Gate PR-b r4 #2: a faulted reader is a reader failure, not a stream timeout, and the good
    # peer stream is kept.
    $okTask = [System.Threading.Tasks.Task]::FromResult([string]'ORIGIN=ok')
    $badTask = [System.Threading.Tasks.Task]::FromException[string]([System.IO.IOException]::new('pipe broke'))
    $g = Get-DaemonCapturedStreams -StdoutTask $okTask -StderrTask $badTask -WaitMs 1000
    # r6 advisory: the same per-reader text as the faulted + pending case below.
    Check "captured streams: faulted stderr reader -> fault reported, stdout kept" 'True|stderr reader faulted: pipe broke|ORIGIN=ok|' "$($g.Done)|$($g.Fault)|$($g.Stdout)|$($g.Stderr)"
    $tcs = [System.Threading.Tasks.TaskCompletionSource[string]]::new()
    $g = Get-DaemonCapturedStreams -StdoutTask $okTask -StderrTask $tcs.Task -WaitMs 200
    Check "captured streams: an open stream -> not done, no fault, stdout kept" 'False||ORIGIN=ok' "$($g.Done)|$($g.Fault)|$($g.Stdout)"
    # Gate PR-b r5 #1: a reader that already faulted while its peer is still open. WaitAll returns
    # false without throwing; the fault must still be reported, not hidden behind a timeout.
    $tcs2 = [System.Threading.Tasks.TaskCompletionSource[string]]::new()
    $g = Get-DaemonCapturedStreams -StdoutTask $badTask -StderrTask $tcs2.Task -WaitMs 200
    CheckTrue "captured streams: faulted + pending -> not done, fault kept" ((-not $g.Done) -and ("$($g.Fault)" -like '*stdout reader faulted: pipe broke*')) "$($g.Done)|$($g.Fault)"
    $ctsC = [System.Threading.CancellationTokenSource]::new(); $ctsC.Cancel()
    $cancelTask = [System.Threading.Tasks.Task]::FromCanceled[string]($ctsC.Token)
    $tcs3 = [System.Threading.Tasks.TaskCompletionSource[string]]::new()
    $g = Get-DaemonCapturedStreams -StdoutTask $tcs3.Task -StderrTask $cancelTask -WaitMs 200
    CheckTrue "captured streams: cancelled + pending -> not done, cancellation kept" ((-not $g.Done) -and ("$($g.Fault)" -like '*stderr reader was cancelled*')) "$($g.Done)|$($g.Fault)"
    # Gate PR-b r4 #3: the remainder both waits take, deterministically.
    Check "captured remaining: 1500 bound, 400 used -> 1100" 1100 (Get-DaemonCapturedRemainingMs -BoundMs 1500 -ElapsedMs 400)
    Check "captured remaining: 1500 bound, 1600 used -> 0 (never negative)" 0 (Get-DaemonCapturedRemainingMs -BoundMs 1500 -ElapsedMs 1600)
    # Gate PR-b r4 #1: DeadlineUtc alone (TimeoutMs left at 0) also caps stream collection. The
    # root exits at once, a descendant keeps stderr for 30s; the capture fails as a stream timeout
    # well inside the 5s default it used to get.
    $gpidFile4 = Join-Path $root 'grandchild4.pid'
    $swS = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-DaemonProcessCaptured -FilePath $layout.Python -Arguments @('-c', $gcode3, $gpidFile4) -DeadlineUtc ([DateTime]::UtcNow.AddMilliseconds(2000))
    $swS.Stop()
    if (Test-Path -LiteralPath $gpidFile4) { try { Stop-Process -Id ([int](Get-Content -LiteralPath $gpidFile4 -Raw)) -Force -ErrorAction SilentlyContinue } catch { } }
    Check "captured: deadline only, inherited pipe -> stream timeout within the deadline" 'False|True' "$($r.Ok)|$($r.StreamTimedOut)"
    CheckTrue "captured: deadline only, inherited pipe -> returns before the 5s default (< 4s)" ($swS.Elapsed.TotalSeconds -lt 4) "$($swS.Elapsed.TotalSeconds)s"
    # Release the abandoned mutex for the tests below.
    $ab = $false
    $m3 = Enter-DaemonCheckoutLock -TimeoutMs 5000 -Name $mutexName -Abandoned ([ref]$ab)
    if ($m3) { Exit-DaemonCheckoutLock $m3 }

    Write-Host "conductor: Invoke-ConductorBounded -DaemonLayout (gate PR-b r1 #9)"
    . (Join-Path $repoRoot 'deploy/lib/ConductorBudget.ps1')
    $tmpC = Join-Path $root 'conductor-tmp'
    $copts = @{ MutexName = $mutexName; Lister = $noList }
    Set-DaemonUpdateMarker -Layout $layout -Target $sha -Phase 'deps'
    $c = Invoke-ConductorBounded -FilePath 'unused' -Arguments @('-c', 'pass') -HardBudgetSeconds 30 -TempDirectory $tmpC -DaemonLayout $layout -DaemonStartOptions $copts
    Clear-DaemonUpdateMarker -Layout $layout
    Check "conductor: refused start -> exit 15" $ConductorDaemonRefusedExitCode $c.code
    CheckTrue "conductor: refused start -> spawn-refused payload row" ((@($c.lines) -join "`n") -like '*MINDWIRE_SPAWN_REFUSED_PAYLOAD*"exc_type":"DaemonPythonRefused"*') (@($c.lines) -join ' | ')
    CheckTrue "conductor: refused start -> nothing started (no pid)" ($null -eq $c.pid)
    $c = Invoke-ConductorBounded -FilePath 'unused' -Arguments @('-c', 'import sys; print("out-line"); sys.stderr.write("err-line\n"); sys.exit(3)') -HardBudgetSeconds 30 -TempDirectory $tmpC -DaemonLayout $layout -DaemonStartOptions $copts
    Check "conductor: ordinary exit -> the child's code, not killed" '3|False' "$($c.code)|$($c.killed)"
    CheckTrue "conductor: ordinary exit -> stdout and stderr lines propagated" ((@($c.lines) -contains 'out-line') -and (@($c.lines) -contains 'err-line')) (@($c.lines) -join ' | ')
    $c = Invoke-ConductorBounded -FilePath 'unused' -Arguments @('-c', 'import time; time.sleep(60)') -HardBudgetSeconds 3 -TempDirectory $tmpC -DaemonLayout $layout -DaemonStartOptions $copts -KillGraceMs 5000
    Check "conductor: budget kill, confirmed -> exit 6, killed, confirmed" "$ConductorRunKilledExitCode|True|True" "$($c.code)|$($c.killed)|$($c.confirmed)"
    CheckTrue "conductor: budget kill -> run_killed line" ((@($c.lines) -join "`n") -like "*$ConductorRunKilledEventKind budget_s=3*") (@($c.lines) -join ' | ')
    $fakeStop = { param($p, $g) try { $p.Kill($true) } catch { }; $null = $p.WaitForExit(5000); return @{ confirmed = $false; survivors = @(99999); listed = $true } }
    $c = Invoke-ConductorBounded -FilePath 'unused' -Arguments @('-c', 'import time; time.sleep(60)') -HardBudgetSeconds 3 -TempDirectory $tmpC -DaemonLayout $layout -DaemonStartOptions $copts -DaemonTreeStopper $fakeStop
    Check "conductor: budget kill, unconfirmed -> exit 7, not confirmed" "$ConductorKillUnconfirmedExitCode|True|False" "$($c.code)|$($c.killed)|$($c.confirmed)"
    CheckTrue "conductor: unconfirmed -> run_kill_unconfirmed line names the survivor" ((@($c.lines) -join "`n") -like '*conductor.run_kill_unconfirmed*survivors=99999*') (@($c.lines) -join ' | ')
    # Gate PR-b2 r1 #2: the stopper confirms the kill, but a descendant it never saw still holds the
    # output pipe. The kill event is kept; cleanup is reported unconfirmed (exit 7), never exit 6.
    $escPid = Join-Path $root 'escaped-child.pid'
    $escCode = 'import subprocess, sys, time; c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]); open(sys.argv[1], "w").write(str(c.pid)); time.sleep(60)'
    $rootOnlyStop = { param($p, $g) try { $p.Kill($false) } catch { }; $null = $p.WaitForExit(5000); return @{ confirmed = $true; survivors = @(); listed = $true } }
    $c = Invoke-ConductorBounded -FilePath 'unused' -Arguments @('-c', $escCode, $escPid) -HardBudgetSeconds 3 -TempDirectory $tmpC -DaemonLayout $layout -DaemonStartOptions $copts -DaemonTreeStopper $rootOnlyStop -KillGraceMs 1500
    if (Test-Path -LiteralPath $escPid) { try { Stop-Process -Id ([int](Get-Content -LiteralPath $escPid -Raw)) -Force -ErrorAction SilentlyContinue } catch { } }
    Check "conductor: confirmed kill but escaped pipe holder -> exit 7, killed, not confirmed" "$ConductorKillUnconfirmedExitCode|True|False" "$($c.code)|$($c.killed)|$($c.confirmed)"
    CheckTrue "conductor: escaped pipe holder -> run_killed event kept and cleanup_unconfirmed line" (((@($c.lines) -join "`n") -like "*$ConductorRunKilledEventKind budget_s=3*") -and ((@($c.lines) -join "`n") -like '*conductor.run_cleanup_unconfirmed*streams_unclosed_after_exit*')) (@($c.lines) -join ' | ')
}
finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}

# --- grep test: nothing under deploy/ runs `uv run`, `uv sync` or `uv pip` (r14) --------------------
# The daemon venv is synced in one place, sync-repo's `uv sync --locked`, and every daemon Python is
# started by Start-DaemonPython. Token-based, so comments and log strings that mention uv do not
# count: a violation is a `uv` (or `...uv.exe`) token directly followed by run / sync / pip, or a
# process whose FileName / -FilePath is uv.
Write-Host "grep: no uv run / sync / pip under deploy/"
function Get-UvViolations {
    param([string]$Path)
    $tokens = $null; $errs = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errs)
    $code = @($tokens | Where-Object { $_.Kind -ne 'Comment' -and $_.Kind -ne 'NewLine' -and $_.Kind -ne 'LineContinuation' })
    $isUv = { param($t) $v = if ($t.PSObject.Properties.Name -contains 'Value') { "$($t.Value)" } else { $t.Text }; ($v -split '[\\/]')[-1] -imatch '^uv(\.exe)?$' }
    $hits = @()
    for ($i = 0; $i -lt $code.Count; $i++) {
        if (-not (& $isUv $code[$i])) { continue }
        $j = $i + 1
        while ($j -lt $code.Count -and $code[$j].Kind -in @('Comma', 'LParen', 'AtParen')) { $j++ }
        $next = if ($j -lt $code.Count) { if ($code[$j].PSObject.Properties.Name -contains 'Value') { "$($code[$j].Value)" } else { $code[$j].Text } } else { '' }
        $prev = @($code[[Math]::Max(0, $i - 3)..[Math]::Max(0, $i - 1)] | ForEach-Object { $_.Text }) -join ' '
        if ($next -imatch '^(run|sync|pip)$' -or $prev -imatch '(FileName\s*=|-FilePath)\s*$') {
            $hits += "$([System.IO.Path]::GetFileName($Path)):$($code[$i].Extent.StartLineNumber)"
        }
    }
    return , $hits
}
$planted = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-uvgrep-" + [guid]::NewGuid().ToString('N') + '.ps1')
try {
    [System.IO.File]::WriteAllText($planted, "# uv run in a comment is fine`n`$x = 'uv sync is fine in a sentence'`n& uv run python -c 1`n`$a = @('uv', 'pip', 'list')`n`$psi.FileName = 'uv'`n")
    Check "grep: the self-test finds exactly the three planted launches" 3 (Get-UvViolations $planted).Count
}
finally { Remove-Item -LiteralPath $planted -Force -ErrorAction SilentlyContinue }
$deployDir = Join-Path $repoRoot 'deploy'
$all = @(Get-ChildItem -LiteralPath $deployDir -Recurse -Filter '*.ps1' | ForEach-Object { Get-UvViolations $_.FullName } | ForEach-Object { $_ })
# PR-b/PR-c split (Bohr msg-14186): the probes' default launcher moves to Start-DaemonPython in PR-c.
# Until then exactly that one line is allowed; PR-c deletes this exception.
$probeLine = @(Select-String -LiteralPath (Join-Path $deployDir 'run-conductor-scheduled.ps1') -SimpleMatch "[string[]]`$Launcher = @('uv', 'run', 'python')")
Check "grep: exactly one probe default launcher left for PR-c" 1 $probeLine.Count
$all = @($all | Where-Object { $probeLine.Count -ne 1 -or $_ -ne "run-conductor-scheduled.ps1:$($probeLine[0].LineNumber)" })
Check "grep: no uv run / sync / pip launch under deploy/ (found: $($all -join ', '))" 0 $all.Count
# The sync-repo checks (Bohr r8, enforced here since PR-b2; gate PR-b2 r1 #10): sync-repo.ps1 reaches
# uv only through Invoke-Uv, every Invoke-Uv call is exactly `sync --locked`, and $Uv is invoked
# only inside Invoke-Uv. Still outstanding: the probes' default launcher (the PR-c exception above).
Write-Host "grep: sync-repo reaches uv only as Invoke-Uv sync --locked"
$srPath = Join-Path $deployDir 'sync-repo.ps1'
$srAst = [System.Management.Automation.Language.Parser]::ParseFile($srPath, [ref]$null, [ref]$null)
$srCalls = @($srAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-Uv' }, $true))
CheckTrue "grep: sync-repo calls Invoke-Uv at least once" ($srCalls.Count -ge 1) "$($srCalls.Count)"
$srBad = @($srCalls | Where-Object { $_.Extent.Text -cne "Invoke-Uv @('sync', '--locked')" } | ForEach-Object { "line $($_.Extent.StartLineNumber): $($_.Extent.Text)" })
Check "grep: every Invoke-Uv call is sync --locked (found: $($srBad -join '; '))" 0 $srBad.Count
$uvFn = $srAst.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-Uv' }, $true)
$srUvUses = @($srAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.InvocationOperator -ne 'Unknown' -and $n.CommandElements[0].Extent.Text -eq '$Uv' }, $true) |
    Where-Object { $_.Extent.StartOffset -lt $uvFn.Extent.StartOffset -or $_.Extent.EndOffset -gt $uvFn.Extent.EndOffset })
Check "grep: `$Uv is invoked only inside Invoke-Uv" 0 $srUvUses.Count

if ($script:failures -gt 0) { Write-Host "$script:failures check(s) FAILED"; exit 1 }
Write-Host "all checks passed"
