# deploy/DaemonPython.ps1 — the one place that decides whether, and how, the daemon's Python runs.
#
# Thread: T-daemon-venv-editable-install-points-at-slot (design r14, Bohr msg-12553; go: Einstein
# msg-12554). Dot-sourced by deploy/run-conductor-scheduled.ps1, deploy/run-conductor.ps1,
# deploy/run-stall-ledger-tick.ps1 and deploy/sync-repo.ps1. Nothing here runs on dot-source.
#
# WHY: on 2026-12-14 00:40:02Z an implementer turn ran `uv run --active` in its clone slot. The turn
# had inherited the daemon venv's VIRTUAL_ENV from the conductor (which was started by `uv run`), so
# uv re-installed the SLOT's project into the DAEMON venv: the editable `.pth` pointed at the slot's
# `src` until another `uv run` (the stall-ledger task's, 00:42:26Z) happened to sync it back. Any
# daemon Python started in between would have imported unreviewed slot code. The rules below make
# the daemon import only the deployed, reviewed commit, and stop (fail-closed) when it cannot.
#
# THE RULES
#   1. Environment. Remove-DaemonVenvEnv drops VIRTUAL_ENV, UV_PROJECT_ENVIRONMENT, PYTHONPATH,
#      PYTHONHOME and every PATH entry under the daemon's `.venv` from THIS process, so nothing it
#      starts (the conductor, and through it every agent turn) can reach the daemon venv by
#      inheritance. Both entry wrappers call it first.
#   2. Launch. Every daemon Python is started by Start-DaemonPython, in this order:
#        lock -> no update marker -> Test-DaemonImportReady -> python.exe <Get-DaemonPythonArgs> ...
#        -> stdout/stderr read asynchronously from the first moment -> the process is visible to
#        the live-process scan OR has already exited -> unlock.
#      The interpreter is `<checkout>\.venv\Scripts\python.exe` itself, never `uv run`: uv would
#      choose (and sync) an environment on its own.
#   3. Test-DaemonImportReady runs three stages, each only if the previous one passed, so no Python
#      starts before git has vouched for the tree (an untracked src/sitecustomize.py never runs):
#        a. static  — PowerShell only: exactly one editable `.pth` for this package, named
#                     `_editable_impl_spirrow_mindwire.pth`, holding exactly `<checkout>\src`.
#                     Any other shape stops (the editable backend may have changed; we do not
#                     parse `.pth` files in general).
#        b. commit  — git only: on `main`, HEAD == the expected SHA (40 hex), no tracked change in
#                     the whole tree, no untracked file under `src/` (ignored ones included;
#                     `__pycache__/` excepted, see 4).
#        c. origin  — the checked python.exe with the shared args prints find_spec's origin for the
#                     top-level package (find_spec does not execute it); it must be
#                     `<checkout>\src\spirrow_mindwire\__init__.py`.
#      Trust boundary: other `.pth` files and a `sitecustomize` in site-packages were installed by
#      the daemon's own `uv sync --locked` from uv.lock and are trusted as such.
#   4. Get-DaemonPythonArgs = `-I -X utf8 -X pycache_prefix=<data>\state\pycache\<sha>`.
#      -I: no PYTHON* variables, no user site, no script/cwd directory on sys.path. -X utf8 stands
#      in for PYTHONUTF8, which -I ignores. pycache_prefix moves every .pyc read AND write out of the
#      checkout into a per-SHA directory, so a stale `__pycache__` inside the checkout is never read
#      and the per-SHA cache is only written after that SHA passed the check. The prefix root is
#      also the marker the live-process scan looks for.
#   5. The checkout lock is the named mutex `Global\spirrow-mindwire-daemon-checkout`. sync-repo
#      holds it for its whole run; Start-DaemonPython holds it from the check until the started
#      process is visible (or gone). After that, a live daemon Python keeps sync-repo from changing
#      anything (Get-DaemonPythonLiveness), so a long tick never starves the stall-ledger task.
#   6. The update marker (`state\daemon-update.json`) is written by sync-repo right before it
#      first changes the checkout or the venv and removed only on a complete success. While it
#      exists nothing starts and nothing syncs, whoever wrote it and whether or not that process
#      is still alive. Recovery is by a person — see "Update marker recovery" below.
#
# Update marker recovery
#   The marker means a checkout/venv update started and did not finish. Nothing clears it on its
#   own. Steps, in order:
#   1. Make sure no `uv`, `git` or `python` process is still touching the daemon checkout or its
#      venv. If you cannot make sure, you may reboot the host (this affects other scheduled tasks
#      too, so it is your call). After a reboot, check that the marker is still there and that
#      `__deploy_health__` reports the entry points as stopped with `update_marker_present`.
#   2. Check for a leftover `.git\index.lock`, where HEAD points, and that the checkout is clean.
#      HEAD must be either the SHA in `state\deployed-sha.json` or the local `origin/main`.
#   3. Run `deploy\sync-repo.ps1 -ClearUpdateMarker`. Under the lock it requires: the marker exists
#      and is readable, no daemon Python is alive, HEAD as in step 2 and clean, `uv sync --locked`
#      exits 0, Test-DaemonImportReady passes for HEAD, and the launched modules import. Only then
#      it records deps_hash (and the SHA, when HEAD == origin/main) and removes the marker. On any
#      failure it changes nothing and says why.
#   If the marker file itself is unreadable (corrupt), step 3 refuses too: stop following these
#   steps, keep the marker, and investigate by hand. There is no force option on purpose.

$DaemonCheckoutMutexName = 'Global\spirrow-mindwire-daemon-checkout'
$DaemonEditablePthName = '_editable_impl_spirrow_mindwire.pth'
$DaemonPackageName = 'spirrow_mindwire'
$DaemonVenvEnvVars = @('VIRTUAL_ENV', 'UV_PROJECT_ENVIRONMENT', 'PYTHONPATH', 'PYTHONHOME')
$DaemonPythonProcessNames = @('python.exe', 'pythonw.exe')

# All paths derived from the two roots. Tests build a layout over temp directories.
function Get-DaemonLayout {
    param(
        [Parameter(Mandatory)][string]$CheckoutRoot,
        [Parameter(Mandatory)][string]$DataDir
    )
    $checkout = ConvertTo-DaemonFullPath $CheckoutRoot
    $venv = Join-Path $checkout '.venv'
    $state = Join-Path (ConvertTo-DaemonFullPath $DataDir) 'state'
    # The daemon runs on Windows. The POSIX branch exists so the gate's tests run on the Linux CI
    # runner against a venv built there (bin/python, lib/pythonX.Y/site-packages).
    if ($IsWindows -or $null -eq $IsWindows) {
        $site = Join-Path (Join-Path $venv 'Lib') 'site-packages'
        $python = Join-Path (Join-Path $venv 'Scripts') 'python.exe'
    }
    else {
        $lib = @(Get-ChildItem -LiteralPath (Join-Path $venv 'lib') -Directory -Filter 'python*' -ErrorAction SilentlyContinue | Select-Object -First 1)
        $site = if ($lib.Count) { Join-Path $lib[0].FullName 'site-packages' } else { Join-Path (Join-Path $venv 'lib') 'site-packages' }
        $python = Join-Path (Join-Path $venv 'bin') 'python'
    }
    return [pscustomobject]@{
        Checkout        = $checkout
        Src             = Join-Path $checkout 'src'
        Venv            = $venv
        SitePackages    = $site
        Python          = $python
        StateDir        = $state
        DeployedShaPath = Join-Path $state 'deployed-sha.json'
        MarkerPath      = Join-Path $state 'daemon-update.json'
        PycacheRoot     = Join-Path $state 'pycache'
    }
}

function ConvertTo-DaemonFullPath {
    param([Parameter(Mandatory)][string]$Path)
    return [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
}

# Case-insensitive, separator-normalised comparison of two Windows paths.
function Test-DaemonSamePath {
    param([string]$A, [string]$B)
    if ([string]::IsNullOrWhiteSpace($A) -or [string]::IsNullOrWhiteSpace($B)) { return $false }
    try { return (ConvertTo-DaemonFullPath $A) -ieq (ConvertTo-DaemonFullPath $B) } catch { return $false }
}

# True when $Path is $Root or below it.
function Test-DaemonPathUnder {
    param([string]$Path, [string]$Root)
    if ([string]::IsNullOrWhiteSpace($Path) -or [string]::IsNullOrWhiteSpace($Root)) { return $false }
    try {
        $p = ConvertTo-DaemonFullPath $Path
        $r = ConvertTo-DaemonFullPath $Root
    }
    catch { return $false }
    $sep = [System.IO.Path]::DirectorySeparatorChar
    return ($p -ieq $r) -or $p.StartsWith($r + $sep, [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-DaemonSha {
    param([AllowNull()][string]$Sha)
    return (-not [string]::IsNullOrEmpty($Sha)) -and ($Sha -cmatch '^[0-9a-f]{40}$')
}

# ------------------------------------------------------------------------------------------------
# 1. Environment
# ------------------------------------------------------------------------------------------------

# Removes (not blanks) the venv-selecting variables and the daemon venv's PATH entries from this
# process. Removal, not an empty value: how uv reads an empty UV_PROJECT_ENVIRONMENT is uv's
# business, an absent one is not. Process-scoped (Env: drive), so the user's persistent environment
# is untouched.
function Remove-DaemonVenvEnv {
    param([Parameter(Mandatory)][string]$VenvRoot)
    foreach ($name in $DaemonVenvEnvVars) {
        Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
    }
    $path = [Environment]::GetEnvironmentVariable('PATH')
    if ($null -ne $path) {
        $sep = [System.IO.Path]::PathSeparator
        $kept = @($path -split [regex]::Escape([string]$sep) | Where-Object { $_ -and -not (Test-DaemonPathUnder -Path $_ -Root $VenvRoot) })
        [Environment]::SetEnvironmentVariable('PATH', ($kept -join $sep))
    }
}

# ------------------------------------------------------------------------------------------------
# 4. Launch arguments
# ------------------------------------------------------------------------------------------------

function Get-DaemonPythonArgs {
    param(
        [Parameter(Mandatory)]$Layout,
        [Parameter(Mandatory)][string]$Sha
    )
    if (-not (Test-DaemonSha $Sha)) { throw "Get-DaemonPythonArgs: not a 40-hex SHA: '$Sha'" }
    return [string[]]@('-I', '-X', 'utf8', '-X', ('pycache_prefix=' + (Join-Path $Layout.PycacheRoot $Sha)))
}

# ------------------------------------------------------------------------------------------------
# 3. Test-DaemonImportReady
# ------------------------------------------------------------------------------------------------

function New-DaemonCheck {
    param([bool]$Ok, [string]$Stage, [string]$Reason = '', [string]$Observed = '')
    return [pscustomobject]@{ Ok = $Ok; Stage = $Stage; Reason = $Reason; Observed = $Observed }
}

# 3a. Static stage. PowerShell only — no Python starts here.
function Test-DaemonStaticPth {
    param([Parameter(Mandatory)]$Layout)
    $sp = $Layout.SitePackages
    if (-not (Test-Path -LiteralPath $sp -PathType Container)) {
        return New-DaemonCheck $false 'static' "site-packages not found: $sp"
    }
    try {
        $related = @(Get-ChildItem -LiteralPath $sp -Force -ErrorAction Stop |
                Where-Object { -not $_.PSIsContainer -and $_.Name -like '*.pth' -and $_.Name -match 'spirrow[_-]mindwire' })
    }
    catch { return New-DaemonCheck $false 'static' "cannot list site-packages: $($_.Exception.Message)" }
    $names = @($related | ForEach-Object { $_.Name })
    if ($names.Count -ne 1 -or $names[0] -cne $DaemonEditablePthName) {
        return New-DaemonCheck $false 'static' ("expected exactly one $DaemonEditablePthName, found [$($names -join ', ')] " +
            "(the editable backend's format may have changed)") ($names -join ',')
    }
    try { $raw = [System.IO.File]::ReadAllText((Join-Path $sp $DaemonEditablePthName)) }
    catch { return New-DaemonCheck $false 'static' "cannot read ${DaemonEditablePthName}: $($_.Exception.Message)" }
    $lines = @(($raw -replace "`r", '') -split "`n" | Where-Object { $_ -ne '' })
    if ($lines.Count -ne 1) {
        return New-DaemonCheck $false 'static' "$DaemonEditablePthName has $($lines.Count) non-empty lines, expected 1 (the editable backend's format may have changed)" ($lines -join ' | ')
    }
    $line = $lines[0]
    # An `import` line is executed by site.py; the accepted form is a bare path and nothing else.
    if ($line -match '^\s*import[\s\t]' -or -not (Test-DaemonSamePath $line $Layout.Src)) {
        return New-DaemonCheck $false 'static' "$DaemonEditablePthName points at '$line', expected '$($Layout.Src)'" $line
    }
    return New-DaemonCheck $true 'static'
}

# git -C <checkout>, exit code first: an empty output from a failed git is "unknown", never "clean".
function Invoke-DaemonGit {
    param([Parameter(Mandatory)][string]$Checkout, [Parameter(Mandatory)][string[]]$GitArgs)
    try {
        $out = & git -C $Checkout @GitArgs 2>&1
        $code = $LASTEXITCODE
    }
    catch { return [pscustomobject]@{ Ok = $false; Output = "git could not run: $($_.Exception.Message)" } }
    return [pscustomobject]@{
        Ok     = ($code -eq 0)
        Output = (($out | ForEach-Object { "$_" }) -join "`n")
    }
}

function Split-DaemonGitZ {
    param([string]$Text)
    return , @($Text -split "[`0`n]" | Where-Object { $_ -ne '' })
}

# 3b. Commit / cleanliness stage. git only.
function Test-DaemonCheckoutClean {
    param([Parameter(Mandatory)]$Layout, [AllowNull()][string]$ExpectedSha)
    if (-not (Test-DaemonSha $ExpectedSha)) {
        return New-DaemonCheck $false 'commit' "no verified deploy SHA to compare with (got '$ExpectedSha')"
    }
    $c = $Layout.Checkout
    $branch = Invoke-DaemonGit $c @('rev-parse', '--abbrev-ref', 'HEAD')
    if (-not $branch.Ok) { return New-DaemonCheck $false 'commit' "cannot read the branch: $($branch.Output)" }
    if ($branch.Output.Trim() -cne 'main') { return New-DaemonCheck $false 'commit' "checkout is on '$($branch.Output.Trim())', not main" $branch.Output.Trim() }
    $head = Invoke-DaemonGit $c @('rev-parse', 'HEAD')
    if (-not $head.Ok) { return New-DaemonCheck $false 'commit' "cannot read HEAD: $($head.Output)" }
    if ($head.Output.Trim() -cne $ExpectedSha) {
        return New-DaemonCheck $false 'commit' "HEAD $($head.Output.Trim()) is not the deployed $ExpectedSha" $head.Output.Trim()
    }
    $tracked = Invoke-DaemonGit $c @('status', '--porcelain=v1', '-z', '--untracked-files=no')
    if (-not $tracked.Ok) { return New-DaemonCheck $false 'commit' "cannot read status: $($tracked.Output)" }
    $changed = Split-DaemonGitZ $tracked.Output
    if ($changed.Count -gt 0) { return New-DaemonCheck $false 'commit' "tracked files are modified: $($changed -join '; ')" ($changed -join ';') }
    $untracked = Invoke-DaemonGit $c @('ls-files', '-z', '--others', '--', 'src')
    $ignored = Invoke-DaemonGit $c @('ls-files', '-z', '--others', '--ignored', '--exclude-standard', '--', 'src')
    if (-not $untracked.Ok -or -not $ignored.Ok) {
        return New-DaemonCheck $false 'commit' "cannot list untracked files under src: $($untracked.Output) $($ignored.Output)"
    }
    # __pycache__ contents are never read: every launch sets pycache_prefix outside the checkout.
    $extra = @(@((Split-DaemonGitZ $untracked.Output) + (Split-DaemonGitZ $ignored.Output)) |
            Where-Object { $_ -notmatch '(^|/)__pycache__/' } | Sort-Object -Unique)
    if ($extra.Count -gt 0) { return New-DaemonCheck $false 'commit' "untracked files under src: $($extra -join '; ')" ($extra -join ';') }
    return New-DaemonCheck $true 'commit'
}

# 3c. Origin stage — the first Python, started only after 3a and 3b passed.
function Test-DaemonOrigin {
    param(
        [Parameter(Mandatory)]$Layout,
        [Parameter(Mandatory)][string]$Sha,
        [int]$TimeoutSeconds = 120
    )
    $expected = Join-Path (Join-Path $Layout.Src $DaemonPackageName) '__init__.py'
    $code = "import importlib.util as u; s = u.find_spec('$DaemonPackageName'); print('ORIGIN=' + str(s.origin if s else ''))"
    $argv = @(Get-DaemonPythonArgs -Layout $Layout -Sha $Sha) + @('-c', $code)
    $r = Invoke-DaemonProcessCaptured -FilePath $Layout.Python -Arguments $argv -WorkingDirectory $Layout.Checkout -TimeoutSeconds $TimeoutSeconds
    if (-not $r.Ok) { return New-DaemonCheck $false 'origin' "origin probe failed: $($r.Error)" }
    $line = @($r.Stdout -split "`r?`n" | Where-Object { $_.StartsWith('ORIGIN=') } | Select-Object -Last 1)
    $origin = if ($line.Count) { $line[0].Substring(7) } else { '' }
    if (-not (Test-DaemonSamePath $origin $expected)) {
        return New-DaemonCheck $false 'origin' "spirrow_mindwire resolves to '$origin', expected '$expected'" $origin
    }
    return New-DaemonCheck $true 'origin'
}

function Test-DaemonImportReady {
    param(
        [Parameter(Mandatory)]$Layout,
        [AllowNull()][string]$ExpectedSha,
        [int]$OriginTimeoutSeconds = 120
    )
    $static = Test-DaemonStaticPth -Layout $Layout
    if (-not $static.Ok) { return $static }
    $commit = Test-DaemonCheckoutClean -Layout $Layout -ExpectedSha $ExpectedSha
    if (-not $commit.Ok) { return $commit }
    return Test-DaemonOrigin -Layout $Layout -Sha $ExpectedSha -TimeoutSeconds $OriginTimeoutSeconds
}

# Runs one short process to completion with both streams read asynchronously from the start and a
# hard bound. Used for the origin stage (already under the lock).
function Invoke-DaemonProcessCaptured {
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = '',
        [int]$TimeoutSeconds = 120
    )
    $res = [pscustomobject]@{ Ok = $false; Code = $null; Stdout = ''; Stderr = ''; Error = $null }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    foreach ($a in $Arguments) { $psi.ArgumentList.Add([string]$a) }
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    try { $p = [System.Diagnostics.Process]::Start($psi) }
    catch { $res.Error = "cannot start ${FilePath}: $($_.Exception.Message)"; return $res }
    try {
        try { $p.StandardInput.Close() } catch { }
        $o = $p.StandardOutput.ReadToEndAsync()
        $e = $p.StandardError.ReadToEndAsync()
        if (-not $p.WaitForExit($TimeoutSeconds * 1000)) {
            try { $p.Kill($true) } catch { }
            $res.Error = "timed out after ${TimeoutSeconds}s"
            return $res
        }
        $null = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($o, $e), 5000)
        $res.Code = $p.ExitCode
        if ($o.IsCompleted) { $res.Stdout = $o.Result }
        if ($e.IsCompleted) { $res.Stderr = $e.Result }
        if ($res.Code -ne 0) {
            $res.Error = "exit $($res.Code): $(($res.Stderr -replace '\s+', ' ').Trim())"
            return $res
        }
        $res.Ok = $true
        return $res
    }
    finally { try { if (-not $p.HasExited) { $p.Kill($true) } } catch { }; $p.Dispose() }
}

# ------------------------------------------------------------------------------------------------
# 5. The checkout lock
# ------------------------------------------------------------------------------------------------

# Returns the owned mutex, or $null when it could not be had within $TimeoutMs. An abandoned mutex
# (the previous owner died holding it) IS owned by us after WaitOne throws; it is reported through
# $Abandoned and the caller still runs every other check — abandonment never relaxes anything.
function Enter-DaemonCheckoutLock {
    param(
        [int]$TimeoutMs = 30000,
        [string]$Name = $DaemonCheckoutMutexName,
        [ref]$Abandoned
    )
    if ($null -ne $Abandoned) { $Abandoned.Value = $false }
    $m = New-Object System.Threading.Mutex($false, $Name)
    try {
        if ($m.WaitOne($TimeoutMs)) { return $m }
        $m.Dispose()
        return $null
    }
    catch [System.Threading.AbandonedMutexException] {
        if ($null -ne $Abandoned) { $Abandoned.Value = $true }
        return $m
    }
}

function Exit-DaemonCheckoutLock {
    param([AllowNull()]$Mutex)
    if ($null -eq $Mutex) { return }
    try { $Mutex.ReleaseMutex() } catch { }
    $Mutex.Dispose()
}

# ------------------------------------------------------------------------------------------------
# 6. Records: the update marker and the deployed SHA
# ------------------------------------------------------------------------------------------------

# Present / Readable / Content. A present but unreadable marker is still a marker: callers stop.
function Get-DaemonUpdateMarker {
    param([Parameter(Mandatory)]$Layout)
    $p = $Layout.MarkerPath
    if (-not (Test-Path -LiteralPath $p)) { return [pscustomobject]@{ Present = $false; Readable = $false; Content = $null } }
    try {
        $c = Get-Content -LiteralPath $p -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($null -eq $c) { throw 'empty' }
        return [pscustomobject]@{ Present = $true; Readable = $true; Content = $c }
    }
    catch { return [pscustomobject]@{ Present = $true; Readable = $false; Content = $null } }
}

function Write-DaemonJsonAtomic {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)]$Object)
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $tmp = "$Path.tmp"
    [System.IO.File]::WriteAllText($tmp, ($Object | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $Path -Force
}

function Set-DaemonUpdateMarker {
    param([Parameter(Mandatory)]$Layout, [string]$Target = '', [string]$Phase = '')
    $me = Get-Process -Id $PID
    Write-DaemonJsonAtomic -Path $Layout.MarkerPath -Object ([ordered]@{
            pid = $PID; start_time = $me.StartTime.ToUniversalTime().ToString('o')
            target = $Target; phase = $Phase; written_at = (Get-Date).ToUniversalTime().ToString('o')
        })
}

function Clear-DaemonUpdateMarker {
    param([Parameter(Mandatory)]$Layout)
    Remove-Item -LiteralPath $Layout.MarkerPath -Force -ErrorAction Stop
}

# The last verified deploy SHA, or $null (absent, unreadable, or not 40 hex — all "unknown").
function Get-DeployedSha {
    param([Parameter(Mandatory)]$Layout)
    $p = $Layout.DeployedShaPath
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { return $null }
    try {
        $sha = [string](Get-Content -LiteralPath $p -Raw -Encoding utf8 | ConvertFrom-Json).deployed_sha
        if (Test-DaemonSha $sha) { return $sha }
    }
    catch { }
    return $null
}

# Records only a SHA that is both the checkout's HEAD and the deploy target (B9): two 40-hex values
# that are equal. Anything else — missing, short, different — records nothing and returns $false.
function Save-DeployedSha {
    param([Parameter(Mandatory)]$Layout, [AllowNull()][string]$Head, [AllowNull()][string]$Target)
    if (-not (Test-DaemonSha $Head) -or -not (Test-DaemonSha $Target) -or $Head -cne $Target) { return $false }
    Write-DaemonJsonAtomic -Path $Layout.DeployedShaPath -Object ([ordered]@{
            deployed_sha = $Head; recorded_at = (Get-Date).ToUniversalTime().ToString('o')
        })
    return $true
}

# Size and directory count of the per-SHA pycache root, for the deploy log line. Nothing is deleted.
function Get-DaemonPycacheUsage {
    param([Parameter(Mandatory)]$Layout)
    $root = $Layout.PycacheRoot
    if (-not (Test-Path -LiteralPath $root)) { return [pscustomobject]@{ Bytes = 0; ShaDirs = 0 } }
    $dirs = @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)
    $bytes = (@(Get-ChildItem -LiteralPath $root -Recurse -File -ErrorAction SilentlyContinue) | Measure-Object -Property Length -Sum).Sum
    return [pscustomobject]@{ Bytes = [long]($bytes -as [long]); ShaDirs = $dirs.Count }
}

# ------------------------------------------------------------------------------------------------
# Live daemon Python
# ------------------------------------------------------------------------------------------------

# The process rows the liveness scan reads: Name, ProcessId, ExecutablePath, CommandLine. Throws on
# failure; the caller turns a throw into "cannot tell" (fail-closed).
function Get-DaemonProcessRows {
    return @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop |
            Where-Object { $DaemonPythonProcessNames -contains ([string]$_.Name).ToLowerInvariant() } |
            ForEach-Object { [pscustomobject]@{
                    Name = [string]$_.Name; ProcessId = [int]$_.ProcessId
                    ExecutablePath = $_.ExecutablePath; CommandLine = $_.CommandLine
                } })
}

# Which python / pythonw processes belong to the daemon, and which cannot be told apart.
#   daemon    — ExecutablePath under the daemon .venv (the trampoline), or the command line carries
#               the pycache_prefix root (every Start-DaemonPython launch; the trampoline passes the
#               argv on to the base interpreter) or the checkout path.
#   unknown   — not shown to be daemon and ExecutablePath or CommandLine could not be read.
# Ok = $false when the process list itself could not be read. Callers treat Ok=$false and any
# Daemon or Unknown entry the same way: do not change the checkout.
function Get-DaemonPythonLiveness {
    param(
        [Parameter(Mandatory)]$Layout,
        [scriptblock]$Lister = { Get-DaemonProcessRows },
        [int[]]$ExcludePid = @()
    )
    try { $rows = @(& $Lister) }
    catch { return [pscustomobject]@{ Ok = $false; Daemon = @(); Unknown = @(); Error = $_.Exception.Message } }
    $daemon = [System.Collections.Generic.List[int]]::new()
    $unknown = [System.Collections.Generic.List[int]]::new()
    foreach ($r in $rows) {
        if ($ExcludePid -contains [int]$r.ProcessId) { continue }
        if ($DaemonPythonProcessNames -notcontains ([string]$r.Name).ToLowerInvariant()) { continue }
        $exe = [string]$r.ExecutablePath
        $cmd = [string]$r.CommandLine
        $isDaemon = (Test-DaemonPathUnder -Path $exe -Root $Layout.Venv) -or
            ($cmd -and $cmd.IndexOf($Layout.PycacheRoot, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -or
            ($cmd -and $cmd.IndexOf($Layout.Checkout, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
        if ($isDaemon) { $daemon.Add([int]$r.ProcessId); continue }
        if ([string]::IsNullOrEmpty($exe) -or [string]::IsNullOrEmpty($cmd)) { $unknown.Add([int]$r.ProcessId) }
    }
    return [pscustomobject]@{ Ok = $true; Daemon = $daemon.ToArray(); Unknown = $unknown.ToArray(); Error = $null }
}

# ------------------------------------------------------------------------------------------------
# 2. Start-DaemonPython
# ------------------------------------------------------------------------------------------------

# Status is one of:
#   started               — Process, StdoutTask, StderrTask are set; the caller waits and reads.
#   lock-busy             — the checkout lock was not had within LockTimeoutMs (sync in progress).
#   update-marker-present — an unfinished update; see "Update marker recovery".
#   not-ready             — Test-DaemonImportReady failed; Check says which stage and why.
#   start-failed          — the process could not be created.
# Nothing but `started` starts a process. The lock is always released before returning.
#
# Lock release after start: as soon as the new pid shows in the liveness scan, or the process has
# already exited (a finished process reads nothing). If it is alive but not visible, the lock is
# kept and we wait — up to VisibleTimeoutSeconds — for either; the output is already being read, so
# a chatty child cannot block on a full pipe meanwhile. On that timeout the tree is killed (the
# caller's normal timeout path would kill it anyway) and the status stays `started` with
# KilledUnconfirmedVisibility = $true so the caller reports it.
function Start-DaemonPython {
    param(
        [Parameter(Mandatory)]$Layout,
        # The script or `-m module` part and its arguments; the interpreter and shared args are ours.
        [Parameter(Mandatory)][string[]]$Arguments,
        [string]$WorkingDirectory = '',
        [hashtable]$Environment = @{},
        # Written to the child's stdin AFTER both output readers have started, then stdin is closed.
        # $null: stdin is closed at once (nothing in the tree can block reading it).
        [AllowNull()][byte[]]$StdinBytes = $null,
        [int]$LockTimeoutMs = 30000,
        [int]$VisibleTimeoutSeconds = 120,
        [int]$OriginTimeoutSeconds = 120,
        [string]$MutexName = $DaemonCheckoutMutexName,
        [scriptblock]$Lister = { Get-DaemonProcessRows }
    )
    $out = [pscustomobject]@{
        Status = 'lock-busy'; Sha = $null; Check = $null; Marker = $null; Process = $null
        StdoutTask = $null; StderrTask = $null; Argv = $null; LockHeldWaiting = $false
        KilledUnconfirmedVisibility = $false; Error = $null
    }
    $abandoned = $false
    $lock = Enter-DaemonCheckoutLock -TimeoutMs $LockTimeoutMs -Name $MutexName -Abandoned ([ref]$abandoned)
    if ($null -eq $lock) { return $out }
    try {
        $marker = Get-DaemonUpdateMarker -Layout $Layout
        if ($marker.Present) {
            $out.Status = 'update-marker-present'; $out.Marker = $marker
            return $out
        }
        $sha = Get-DeployedSha -Layout $Layout
        $out.Sha = $sha
        $check = Test-DaemonImportReady -Layout $Layout -ExpectedSha $sha -OriginTimeoutSeconds $OriginTimeoutSeconds
        $out.Check = $check
        if (-not $check.Ok) { $out.Status = 'not-ready'; return $out }

        $argv = @(Get-DaemonPythonArgs -Layout $Layout -Sha $sha) + @($Arguments)
        $out.Argv = $argv
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $Layout.Python
        foreach ($a in $argv) { $psi.ArgumentList.Add([string]$a) }
        $psi.WorkingDirectory = if ($WorkingDirectory) { $WorkingDirectory } else { $Layout.Checkout }
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        foreach ($k in $Environment.Keys) { $psi.Environment[[string]$k] = [string]$Environment[$k] }
        try { $proc = [System.Diagnostics.Process]::Start($psi) }
        catch {
            $out.Status = 'start-failed'; $out.Error = $_.Exception.Message
            return $out
        }
        # Reading starts before anything waits or writes (B38).
        $out.StdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $out.StderrTask = $proc.StandardError.ReadToEndAsync()
        try {
            if ($null -ne $StdinBytes -and $StdinBytes.Length -gt 0) {
                $proc.StandardInput.BaseStream.Write($StdinBytes, 0, $StdinBytes.Length)
                $proc.StandardInput.BaseStream.Flush()
            }
        }
        catch { $out.Error = "stdin write failed: $($_.Exception.Message)" }
        finally { try { $proc.StandardInput.Close() } catch { } }
        $out.Process = $proc
        $out.Status = 'started'

        $deadline = [DateTime]::UtcNow.AddSeconds($VisibleTimeoutSeconds)
        $first = $true
        while ($true) {
            if ($proc.HasExited) { break }
            $live = Get-DaemonPythonLiveness -Layout $Layout -Lister $Lister
            if ($live.Ok -and (@($live.Daemon) -contains $proc.Id)) { break }
            if ($proc.HasExited) { break }
            if ($first) { $out.LockHeldWaiting = $true; $first = $false }
            if ([DateTime]::UtcNow -ge $deadline) {
                try { $proc.Kill($true) } catch { }
                $null = $proc.WaitForExit(10000)
                $out.KilledUnconfirmedVisibility = $true
                break
            }
            Start-Sleep -Milliseconds 200
        }
        return $out
    }
    finally { Exit-DaemonCheckoutLock $lock }
}

# ------------------------------------------------------------------------------------------------
# Bounded run of one daemon Python to completion
# ------------------------------------------------------------------------------------------------

# Start-DaemonPython, then wait for the process within ONE bound counted from the call (the
# visibility wait inside Start-DaemonPython included), kill the whole tree on expiry, and collect
# both streams (already being read since the start). Every wait here is bounded: after the root
# exits the stream tasks get at most KillGraceMs; a grandchild still holding the pipe is killed and
# reported, not waited on.
#
# Returns the bounded-probe shape the sweep's callers already key on:
#   @{ ok; timedOut; killConfirmed; code; stdout; stderr; elapsedSec; pid; error; status }
#   ok     $true when the process ran to completion within the bound (any exit code)
#   status Start-DaemonPython's Status (`started`, or why nothing was started)
function Invoke-DaemonPythonBounded {
    param(
        [Parameter(Mandatory)]$Layout,
        [Parameter(Mandatory)][string[]]$Arguments,
        [Parameter(Mandatory)][int]$TimeoutSeconds,
        [string]$Label = 'daemon-python',
        [int]$KillGraceMs = 5000,
        [string]$WorkingDirectory = '',
        [hashtable]$Environment = @{},
        [AllowNull()][byte[]]$StdinBytes = $null,
        [int]$LockTimeoutMs = 30000,
        [string]$MutexName = $DaemonCheckoutMutexName,
        [scriptblock]$Lister = { Get-DaemonProcessRows },
        [scriptblock]$Log = { param($m) }
    )
    $result = @{
        ok = $false; timedOut = $false; killConfirmed = $false; code = $null
        stdout = ''; stderr = ''; elapsedSec = 0.0; pid = $null; error = $null; status = $null
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $s = Start-DaemonPython -Layout $Layout -Arguments $Arguments -WorkingDirectory $WorkingDirectory `
        -Environment $Environment -StdinBytes $StdinBytes -LockTimeoutMs $LockTimeoutMs `
        -VisibleTimeoutSeconds $TimeoutSeconds -MutexName $MutexName -Lister $Lister
    $result.status = $s.Status
    if ($s.Status -ne 'started') {
        $why = switch ($s.Status) {
            'not-ready' { "the daemon checkout failed its readiness check ($($s.Check.Stage): $($s.Check.Reason))" }
            'update-marker-present' { 'an earlier update did not finish (state/daemon-update.json); see "Update marker recovery" in deploy/DaemonPython.ps1' }
            'lock-busy' { 'the checkout lock is busy (sync in progress)' }
            default { "could not start: $($s.Error)" }
        }
        $result.error = "daemon python not started [$($s.Status)]: $why"
        & $Log "DAEMON-PYTHON-REFUSED label=$Label status=$($s.Status)"
        return $result
    }
    $proc = $s.Process
    try {
        $result.pid = $proc.Id
        if ($s.LockHeldWaiting) { & $Log "DAEMON-PYTHON-LOCK-HELD label=$Label pid=$($proc.Id) (alive but not yet visible to the process scan; lock kept until visible or exited)" }
        $leftMs = [Math]::Max(0, [int]($TimeoutSeconds * 1000 - $sw.ElapsedMilliseconds))
        if ($s.KilledUnconfirmedVisibility -or -not $proc.WaitForExit($leftMs)) {
            $result.timedOut = $true
            try { $proc.Kill($true) } catch { }
            $result.killConfirmed = [bool]$proc.WaitForExit($KillGraceMs)
            $sw.Stop()
            $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
            if (-not $result.killConfirmed) { & $Log "KILL-UNCONFIRMED pid=$($result.pid) label=$Label" }
            & $Log "TIMEOUT label=$Label elapsed=$($result.elapsedSec)s pid=$($result.pid) (bound ${TimeoutSeconds}s, process tree killed)"
            $result.error = "timed out after ${TimeoutSeconds}s (process tree killed)"
            return $result
        }
        $result.code = $proc.ExitCode
        $streamsDone = $false
        try { $streamsDone = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($s.StdoutTask, $s.StderrTask), $KillGraceMs) }
        catch { $streamsDone = $false }
        $sw.Stop()
        $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
        if (-not $streamsDone) {
            try { $proc.Kill($true) } catch { }
            & $Log "STREAMS-UNCLOSED label=$Label pid=$($result.pid) exit=$($result.code)"
            $result.error = "process exited $($result.code) but its output streams did not close within ${KillGraceMs}ms"
            return $result
        }
        $result.stdout = $s.StdoutTask.Result
        $result.stderr = $s.StderrTask.Result
        $result.ok = $true
        return $result
    }
    finally {
        try { if (-not $proc.HasExited) { $proc.Kill($true) } } catch { }
        $proc.Dispose()
    }
}
