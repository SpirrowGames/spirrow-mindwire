# deploy/DaemonPython.ps1 — the one place that decides whether, and how, the daemon's Python runs.
#
# Thread: T-daemon-venv-editable-install-points-at-slot (design r14, Bohr msg-12553; go: Einstein
# msg-12554). Nothing here runs on dot-source.
#
# STATUS: preparatory. No production entry point dot-sources this module yet: sync-repo.ps1,
# run-conductor-scheduled.ps1, run-conductor.ps1 and run-stall-ledger-tick.ps1 still launch the
# daemon as before, through `uv run`. Until the follow-up PR (PR-b) wires every entry point to it and
# adds launcher-level tests, the rules below describe what this module enforces WHEN CALLED, not a
# protection the daemon has today (gate r1 #1 / #5, fix_cut).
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
#      inheritance. The entry wrappers are to call it first (PR-b).
#   2. Launch. Every daemon Python is to be started by Start-DaemonPython (PR-b), in this order:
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
# Update marker recovery (applies once PR-b lands: sync-repo.ps1 and its -ClearUpdateMarker switch
# are wired in that PR; until then no production script writes the marker)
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
#      failure it keeps the marker and says why. It does not roll back: a `uv sync` that already
#      changed the venv before a later check failed stays changed, behind the kept marker.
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
    # Python's text reader ends a line at CRLF, CR or LF; split the same way so a lone CR cannot
    # join two entries into one that matches (gate r1 #4).
    $lines = @($raw -split "`r`n|`r|`n" | Where-Object { $_ -ne '' })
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
        [int]$TimeoutSeconds = 120,
        [int]$TimeoutMs = 0,
        [Nullable[datetime]]$DeadlineUtc = $null
    )
    $expected = Join-Path (Join-Path $Layout.Src $DaemonPackageName) '__init__.py'
    $code = "import importlib.util as u; s = u.find_spec('$DaemonPackageName'); print('ORIGIN=' + str(s.origin if s else ''))"
    $argv = @(Get-DaemonPythonArgs -Layout $Layout -Sha $Sha) + @('-c', $code)
    $r = Invoke-DaemonProcessCaptured -FilePath $Layout.Python -Arguments $argv -WorkingDirectory $Layout.Checkout -TimeoutSeconds $TimeoutSeconds -TimeoutMs $TimeoutMs -DeadlineUtc $DeadlineUtc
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
        [int]$OriginTimeoutSeconds = 120,
        [int]$OriginTimeoutMs = 0,
        # Gate PR-b r3 #1: the absolute deadline is carried down to the origin probe, which
        # recomputes its allowance at its own spawn (after the static and checkout checks spent time).
        [Nullable[datetime]]$DeadlineUtc = $null
    )
    $static = Test-DaemonStaticPth -Layout $Layout
    if (-not $static.Ok) { return $static }
    $commit = Test-DaemonCheckoutClean -Layout $Layout -ExpectedSha $ExpectedSha
    if (-not $commit.Ok) { return $commit }
    return Test-DaemonOrigin -Layout $Layout -Sha $ExpectedSha -TimeoutSeconds $OriginTimeoutSeconds -TimeoutMs $OriginTimeoutMs -DeadlineUtc $DeadlineUtc
}

# Collects a captured call's two reader tasks within WaitMs (gate PR-b r4 #2). Done is false only
# when WaitAll returned false (a stream still open: a timeout). A reader that faulted or was
# cancelled is reported in Fault, whether or not its peer has finished (r5 #1), never as a
# timeout, and only successfully completed reads are taken, so a good peer stream is kept (pinned by tests/Test-DaemonPython.ps1 "captured streams: ...").
function Get-DaemonCapturedStreams {
    param([Parameter(Mandatory)]$StdoutTask, [Parameter(Mandatory)]$StderrTask, [int]$WaitMs = 5000)
    $out = [pscustomobject]@{ Done = $true; Fault = $null; Stdout = ''; Stderr = '' }
    try { $out.Done = [bool][System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($StdoutTask, $StderrTask), $WaitMs) }
    catch { $out.Fault = $_.Exception.GetBaseException().Message }
    # Gate PR-b r5 #1: WaitAll returns false without throwing when one reader has already faulted
    # and its peer is still open, so each task is inspected on its own as well. A known reader
    # failure is kept even while the peer is pending (Done stays false; the caller reports Fault
    # first). Pinned by tests/Test-DaemonPython.ps1 "captured streams: faulted + pending ...".
    # r6 advisory: the per-reader text (stream name + reason) is used whether or not WaitAll threw,
    # so the same failure reads the same; the bare WaitAll message stays only as a fallback.
    $faults = @()
    foreach ($pair in @(@('stdout', $StdoutTask), @('stderr', $StderrTask))) {
        $t = $pair[1]
        if ($t.IsFaulted) {
            $msg = if ($null -ne $t.Exception) { $t.Exception.GetBaseException().Message } else { 'faulted' }
            $faults += "$($pair[0]) reader faulted: $msg"
        } elseif ($t.IsCanceled) { $faults += "$($pair[0]) reader was cancelled" }
    }
    if ($faults.Count -gt 0) { $out.Fault = $faults -join '; ' }
    try { if ($StdoutTask.IsCompletedSuccessfully) { $out.Stdout = $StdoutTask.Result } } catch { }
    try { if ($StderrTask.IsCompletedSuccessfully) { $out.Stderr = $StderrTask.Result } } catch { }
    return $out
}

# What is left of a captured call's bound after ElapsedMs of it was used (never negative). Both the
# root wait and stream collection take their allowance from here (gate PR-b r3 #1 / r4 #3; pinned
# by tests/Test-DaemonPython.ps1 "captured remaining: ...").
function Get-DaemonCapturedRemainingMs {
    param([Parameter(Mandatory)][double]$BoundMs, [Parameter(Mandatory)][double]$ElapsedMs)
    return [int][Math]::Max(0, $BoundMs - $ElapsedMs)
}

# Runs one short process to completion with both streams read asynchronously from the start and a
# hard bound. Used for the origin stage (already under the lock).
function Invoke-DaemonProcessCaptured {
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = '',
        [int]$TimeoutSeconds = 120,
        # Gate PR-b r2 #2: when > 0, the whole call (process and stream collection) is bounded by
        # this many milliseconds instead of TimeoutSeconds, so a caller can pass its exact remainder.
        [int]$TimeoutMs = 0,
        # Gate PR-b r3 #1: when set, the bound is also capped by what is left of this deadline,
        # measured here (not when the caller sampled it), and nothing is started once it has passed
        # (pinned by tests/Test-DaemonPython.ps1 "captured: deadline passed before the spawn").
        [Nullable[datetime]]$DeadlineUtc = $null
    )
    $res = [pscustomobject]@{ Ok = $false; Code = $null; Stdout = ''; Stderr = ''; Error = $null; TimedOut = $false; StreamTimedOut = $false }
    $boundMs = if ($TimeoutMs -gt 0) { $TimeoutMs } else { $TimeoutSeconds * 1000 }
    $swCap = [System.Diagnostics.Stopwatch]::StartNew()
    if ($null -ne $DeadlineUtc) {
        $leftMs = [Math]::Floor(($DeadlineUtc - [DateTime]::UtcNow).TotalMilliseconds)
        if ($leftMs -le 0) {
            $res.TimedOut = $true
            $res.Error = 'the deadline passed before the process start; nothing was started'
            return $res
        }
        $boundMs = [int][Math]::Min([double]$boundMs, $leftMs)
    }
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
    if ($null -ne $DeadlineUtc -and $swCap.ElapsedMilliseconds -ge $boundMs) {
        $res.TimedOut = $true
        $res.Error = 'the deadline passed before the process start; nothing was started'
        return $res
    }
    try { $p = [System.Diagnostics.Process]::Start($psi) }
    catch { $res.Error = "cannot start ${FilePath}: $($_.Exception.Message)"; return $res }
    try {
        try { $p.StandardInput.Close() } catch { }
        $o = $p.StandardOutput.ReadToEndAsync()
        $e = $p.StandardError.ReadToEndAsync()
        # Gate PR-b r3 #1: the wait gets what is left of the bound after setup and start, not all of it.
        $waitMs = Get-DaemonCapturedRemainingMs -BoundMs $boundMs -ElapsedMs $swCap.ElapsedMilliseconds
        if (-not $p.WaitForExit($waitMs)) {
            try { $p.Kill($true) } catch { }
            $res.TimedOut = $true
            $res.Error = "timed out after ${boundMs}ms"
            return $res
        }
        # Gate PR-b r4 #1: stream collection is capped by the remaining bound whenever a bound was
        # asked for, by TimeoutMs or by DeadlineUtc alone (pinned by tests/Test-DaemonPython.ps1
        # "captured: deadline only, inherited pipe -> stream timeout within the deadline").
        $streamMs = if ($TimeoutMs -gt 0 -or $null -ne $DeadlineUtc) {
            [int][Math]::Min(5000, (Get-DaemonCapturedRemainingMs -BoundMs $boundMs -ElapsedMs $swCap.ElapsedMilliseconds))
        } else { 5000 }
        $got = Get-DaemonCapturedStreams -StdoutTask $o -StderrTask $e -WaitMs $streamMs
        $res.Code = $p.ExitCode
        $res.Stdout = $got.Stdout; $res.Stderr = $got.Stderr
        $streamsDone = $got.Done
        if ($null -ne $got.Fault) {
            $res.Error = "the root exited $($res.Code) but reading its output failed: $($got.Fault)"
            return $res
        }
        # Gate PR-b r3 #2: an output stream still open after the root exited (a descendant holds the
        # pipe) is a failed capture, even when the completed stream looks right (pinned by
        # tests/Test-DaemonPython.ps1 "captured: root exits 0, inherited pipe -> not ok, stream timeout").
        if (-not $streamsDone) {
            $res.StreamTimedOut = $true
            $res.Error = "the root exited $($res.Code) but its output streams did not close within ${streamMs}ms (a descendant may hold a pipe)"
            return $res
        }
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
    # File.Move, not Move-Item: Move-Item onto an existing directory moves the file INTO it and
    # reports success, so a record written to a path that is a directory would be lost silently
    # (the integration fixture that pins this, tests/Test-SyncRepo.ps1 "record fails -> failed, not
    # updated", moves to PR-b2 with sync-repo's record writer).
    [System.IO.File]::Move($tmp, $Path, $true)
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
#   kill-unconfirmed      — a process WAS started (Process, StdoutTask, StderrTask are set), never
#                           became visible within VisibleTimeoutSeconds, was sent a tree kill, and
#                           its exit could not be confirmed. The fail-closed update marker (phase
#                           `launch-kill-unconfirmed`) was written and read back under the lock — present, parseable
#                           JSON, and carrying that phase —
#                           (MarkerWritten = $true), so every later Start-DaemonPython refuses with
#                           `update-marker-present` until an operator clears it. The caller still
#                           owns the process and both stream tasks: it must not assume the child is
#                           gone, should report the pid, and must keep draining or disposing them.
#   lock-busy             — the checkout lock was not had within LockTimeoutMs (sync in progress).
#   update-marker-present — an unfinished update; see "Update marker recovery".
#   not-ready             — Test-DaemonImportReady failed; Check says which stage and why.
#   start-failed          — the process could not be created.
# Only `started` and `kill-unconfirmed` have started a process. The lock is always released
# before returning.
#
# Lock release after start: as soon as the new pid shows in the liveness scan, or the process has
# already exited (a finished process reads nothing). If it is alive but not visible, the lock is
# kept and we wait — up to VisibleTimeoutSeconds — for either; the output is already being read, so
# a chatty child cannot block on a full pipe meanwhile. On that timeout the tree is killed
# (KillAttempted = $true). If its exit is then confirmed (KillConfirmed = $true) the status stays
# `started`. If not, the marker above is written and verified; if writing or verifying it fails
# (MarkerWritten = $false, MarkerError says why), the lock is NOT released: we keep it, retrying the
# kill and the marker, until the process becomes visible, exits, or the marker lands (gate r2 #1).
# Pinned by tests/Test-DaemonPython.ps1 ("timeout:" checks).
function Start-DaemonPython {
    param(
        [Parameter(Mandatory)]$Layout,
        # The script or `-m module` part and its arguments; the interpreter and shared args are ours.
        [Parameter(Mandatory)][string[]]$Arguments,
        [string]$WorkingDirectory = '',
        [hashtable]$Environment = @{},
        # Written to the child's stdin AFTER both output readers have started, asynchronously (gate
        # PR-b r1 #1): the write is started and its task returned as StdinTask, so a child that never
        # reads cannot block this function while it holds the lock. The CALLER then owns StdinTask
        # and closing stdin (Invoke-DaemonPythonBounded does both under its deadline).
        # $null: stdin is closed at once (nothing in the tree can block reading it).
        [AllowNull()][byte[]]$StdinBytes = $null,
        [int]$LockTimeoutMs = 30000,
        [int]$VisibleTimeoutSeconds = 120,
        [int]$OriginTimeoutSeconds = 120,
        # Gate PR-b r1 #2: one call-wide deadline (UTC). When set, the lock wait, the origin check
        # and the visibility wait each get at most the time left, and nothing is started once it has
        # passed (Status 'deadline-expired'; pinned by tests/Test-DaemonPython.ps1 "deadline:").
        [AllowNull()][Nullable[datetime]]$DeadlineUtc = $null,
        [string]$MutexName = $DaemonCheckoutMutexName,
        [scriptblock]$Lister = { Get-DaemonProcessRows },
        # Test seams for the timeout path. Terminator kills the tree and returns $true only when the
        # exit is confirmed; MarkerWriter persists the fail-closed marker (throws on failure).
        [scriptblock]$Terminator = {
            param($p)
            try { $p.Kill($true) } catch { }
            $ok = $false
            try { $ok = $p.WaitForExit(10000) } catch { }
            return [bool]($ok -or $p.HasExited)
        },
        [scriptblock]$MarkerWriter = { param($l) Set-DaemonUpdateMarker -Layout $l -Phase 'launch-kill-unconfirmed' },
        [int]$RetryIntervalMs = 1000
    )
    $out = [pscustomobject]@{
        Status = 'lock-busy'; Sha = $null; Check = $null; Marker = $null; Process = $null
        StdoutTask = $null; StderrTask = $null; Argv = $null; LockHeldWaiting = $false
        KillAttempted = $false; KillConfirmed = $false; MarkerWritten = $false; MarkerError = $null
        Error = $null; StdinError = $null; StdinTask = $null
    }
    $remainingMs = {
        if ($null -eq $DeadlineUtc) { return [double][int]::MaxValue }
        return [Math]::Max(0.0, ($DeadlineUtc - [DateTime]::UtcNow).TotalMilliseconds)
    }
    $expired = { param($stage) $out.Status = 'deadline-expired'; $out.Error = "the call's deadline passed $stage; nothing was started" }
    if ((& $remainingMs) -le 0) { & $expired 'before the checkout lock'; return $out }
    $abandoned = $false
    $lockMs = [int][Math]::Min([double]$LockTimeoutMs, (& $remainingMs))
    $lock = Enter-DaemonCheckoutLock -TimeoutMs $lockMs -Name $MutexName -Abandoned ([ref]$abandoned)
    if ($null -eq $lock) {
        if ($lockMs -lt $LockTimeoutMs -and (& $remainingMs) -le 0) { & $expired 'while waiting for the checkout lock' }
        return $out
    }
    try {
        $marker = Get-DaemonUpdateMarker -Layout $Layout
        if ($marker.Present) {
            $out.Status = 'update-marker-present'; $out.Marker = $marker
            return $out
        }
        $sha = Get-DeployedSha -Layout $Layout
        $out.Sha = $sha
        if ((& $remainingMs) -le 0) { & $expired 'before the readiness check'; return $out }
        # Gate PR-b r2 #2: the origin stage gets the exact millisecond remainder (never rounded up to
        # a second), and running out of time is classified before a readiness failure, so a check
        # that failed because the bound ran out reports deadline-expired, not not-ready (pinned by
        # tests/Test-DaemonPython.ps1 "deadline: expiry during readiness").
        $originMs = [int][Math]::Max(1, [Math]::Min([double]$OriginTimeoutSeconds * 1000, (& $remainingMs)))
        $check = Test-DaemonImportReady -Layout $Layout -ExpectedSha $sha -OriginTimeoutSeconds $OriginTimeoutSeconds -OriginTimeoutMs $originMs -DeadlineUtc $DeadlineUtc
        $out.Check = $check
        if ((& $remainingMs) -le 0) { & $expired 'during the readiness check'; return $out }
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
        # Gate PR-b r2 #2: the last deadline check sits directly before the spawn.
        if ((& $remainingMs) -le 0) { & $expired 'before the process start'; return $out }
        try { $proc = [System.Diagnostics.Process]::Start($psi) }
        catch {
            $out.Status = 'start-failed'; $out.Error = $_.Exception.Message
            return $out
        }
        # Reading starts before anything waits or writes (B38).
        $out.StdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $out.StderrTask = $proc.StandardError.ReadToEndAsync()
        if ($null -ne $StdinBytes -and $StdinBytes.Length -gt 0) {
            try { $out.StdinTask = $proc.StandardInput.BaseStream.WriteAsync($StdinBytes, 0, $StdinBytes.Length) }
            catch {
                $out.StdinError = "stdin write failed: $($_.Exception.Message)"; $out.Error = $out.StdinError
                try { $proc.StandardInput.Close() } catch { }
            }
        }
        else { try { $proc.StandardInput.Close() } catch { } }
        $out.Process = $proc
        $out.Status = 'started'

        $deadline = [DateTime]::UtcNow.AddSeconds($VisibleTimeoutSeconds)
        if ($null -ne $DeadlineUtc -and $DeadlineUtc -lt $deadline) { $deadline = $DeadlineUtc }
        $first = $true
        $stdinClosed = ($null -eq $out.StdinTask)
        while ($true) {
            # A finished stdin write is closed here, so a child that reads to EOF before it becomes
            # visible is not held open by this wait (never blocks: IsCompleted is only polled).
            if (-not $stdinClosed -and $out.StdinTask.IsCompleted) {
                if ($out.StdinTask.IsFaulted -or $out.StdinTask.IsCanceled) {
                    $why = if ($out.StdinTask.Exception) { $out.StdinTask.Exception.GetBaseException().Message } else { 'cancelled' }
                    $out.StdinError = "stdin write failed: $why"
                }
                try { $proc.StandardInput.Close() } catch { if (-not $out.StdinError) { $out.StdinError = "stdin write failed: closing stdin: $($_.Exception.Message)" } }
                $stdinClosed = $true
            }
            if ($proc.HasExited) { if ($out.KillAttempted) { $out.KillConfirmed = $true }; break }
            $live = Get-DaemonPythonLiveness -Layout $Layout -Lister $Lister
            if ($live.Ok -and (@($live.Daemon) -contains $proc.Id)) { break }
            if ($proc.HasExited) { if ($out.KillAttempted) { $out.KillConfirmed = $true }; break }
            if ($first) { $out.LockHeldWaiting = $true; $first = $false }
            if ([DateTime]::UtcNow -ge $deadline) {
                $out.KillAttempted = $true
                $confirmed = $false
                try { $confirmed = [bool](& $Terminator $proc) } catch { }
                if ($confirmed -or $proc.HasExited) { $out.KillConfirmed = $true; break }
                # Exit not confirmed: the marker must land, and be read back, while the lock is still
                # held, so no sync or launch proceeds past a live interpreter the scan cannot see.
                try {
                    & $MarkerWriter $Layout
                    # Read back: present, parseable and carrying the expected phase (gate r3 #1).
                    $rb = Get-DaemonUpdateMarker -Layout $Layout
                    if (-not $rb.Present) { throw 'the marker is not present after writing it' }
                    if (-not $rb.Readable) { throw 'the marker is present but unreadable after writing it' }
                    if ("$($rb.Content.phase)" -ne 'launch-kill-unconfirmed') { throw "the marker read back has phase '$($rb.Content.phase)', not 'launch-kill-unconfirmed'" }
                    $out.MarkerWritten = $true; $out.MarkerError = $null
                }
                catch { $out.MarkerWritten = $false; $out.MarkerError = "$_" }
                if ($out.MarkerWritten) {
                    $out.Status = 'kill-unconfirmed'
                    $out.Error = "pid $($proc.Id) was not visible within ${VisibleTimeoutSeconds}s and its exit could not be confirmed; the update marker was written and verified"
                    break
                }
                # Neither exit nor marker: keep the lock and retry (loop exits on visibility or exit).
                $deadline = [DateTime]::UtcNow.AddMilliseconds($RetryIntervalMs)
            }
            Start-Sleep -Milliseconds 200
        }
        return $out
    }
    finally { Exit-DaemonCheckoutLock $lock }
}

# ------------------------------------------------------------------------------------------------
# 3. Invoke-DaemonPythonBounded — one bounded run of a daemon Python to completion
# ------------------------------------------------------------------------------------------------

# Start-DaemonPython, then wait for the process within ONE bound counted from the call (the
# visibility wait inside Start-DaemonPython included), kill the whole tree on expiry, and collect
# both streams (already being read since the start). After the root exits the stream tasks get at
# most KillGraceMs. Supervision covers the ROOT process only (gate PR-b r1 #4): a descendant still
# holding the pipe after the root exited is not killed by this helper; it is reported as
# cleanupConfirmed = $false with ok = $false (pinned by tests/Test-DaemonPython.ps1 "bounded:
# inherited pipe").
#
# Start-DaemonPython's two process-starting statuses are both handled here (PR-b, Einstein note 3):
#   started          — waited on within the remaining bound; a visibility-timeout kill that was
#                      confirmed (KillAttempted and KillConfirmed) is reported as a timeout.
#   kill-unconfirmed — the child may still be alive and the fail-closed marker is on disk: reported
#                      as a timeout with killConfirmed from one more bounded wait, and the streams
#                      and process are still disposed in `finally`, never left undrained.
# Every other status started nothing and is returned as a refusal (ok = $false, error says why).
#
# Returns the bounded-probe shape the sweep's callers already key on:
#   @{ ok; timedOut; killConfirmed; code; stdout; stderr; elapsedSec; pid; error; status }
#   ok     $true when the process ran to completion within the bound (any exit code)
#   status Start-DaemonPython's Status
# Gate PR-b r1 #8: after a timeout or an unclosed stream, whatever output the readers already have is
# kept. Each task gets at most $GraceMs in total; an unfinished one contributes nothing.
function Get-DaemonPythonFinishedStreams {
    param($StdoutTask, $StderrTask, [int]$GraceMs)
    $allDone = $false
    try { $allDone = [bool][System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($StdoutTask, $StderrTask), $GraceMs) } catch { $allDone = $false }
    $o = ''; $e = ''
    try { if ($StdoutTask.IsCompletedSuccessfully) { $o = $StdoutTask.Result } } catch { }
    try { if ($StderrTask.IsCompletedSuccessfully) { $e = $StderrTask.Result } } catch { }
    # Gate PR-b r2 #3: AllDone says whether both streams closed within the grace, so a caller can
    # report an inherited pipe on every return path.
    return [pscustomobject]@{ Stdout = $o; Stderr = $e; AllDone = $allDone }
}

# Gate PR-b r2 #3: a timeout's cleanup is confirmed only when the root exit is confirmed AND both
# output streams closed (truth table pinned by tests/Test-DaemonPython.ps1 "cleanup decision").
function Get-DaemonTimeoutCleanupConfirmed {
    param([bool]$KillConfirmed, [bool]$StreamsClosed)
    return [bool]($KillConfirmed -and $StreamsClosed)
}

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
        cleanupConfirmed = $true
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $callDeadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $s = Start-DaemonPython -Layout $Layout -Arguments $Arguments -WorkingDirectory $WorkingDirectory `
        -Environment $Environment -StdinBytes $StdinBytes -LockTimeoutMs $LockTimeoutMs `
        -VisibleTimeoutSeconds $TimeoutSeconds -DeadlineUtc $callDeadline -MutexName $MutexName -Lister $Lister
    $result.status = $s.Status
    if ($s.Status -ne 'started' -and $s.Status -ne 'kill-unconfirmed') {
        $why = switch ($s.Status) {
            'not-ready' { "the daemon checkout failed its readiness check ($($s.Check.Stage): $($s.Check.Reason))" }
            'update-marker-present' { 'an earlier update did not finish (state/daemon-update.json); see "Update marker recovery" in deploy/DaemonPython.ps1' }
            'lock-busy' { 'the checkout lock is busy (sync in progress)' }
            'deadline-expired' { "the ${TimeoutSeconds}s bound ran out before the start ($($s.Error))" }
            default { "could not start: $($s.Error)" }
        }
        $result.error = "daemon python not started [$($s.Status)]: $why"
        if ($s.Status -eq 'deadline-expired') { $result.timedOut = $true }
        & $Log "DAEMON-PYTHON-REFUSED label=$Label status=$($s.Status)"
        return $result
    }
    $proc = $s.Process
    try {
        $result.pid = $proc.Id
        if ($s.LockHeldWaiting) { & $Log "DAEMON-PYTHON-LOCK-HELD label=$Label pid=$($proc.Id) (alive but not yet visible to the process scan; lock kept until visible or exited)" }
        # Gate PR-b r1 #1: stdin delivery runs under the same bound as the process. An undelivered
        # input at the deadline is a timeout; a faulted write is a delivery failure (r1 #3).
        $stdinTimedOut = $false
        if ($null -ne $s.StdinTask -and -not $s.KillAttempted) {
            $leftMs = [Math]::Max(0, [int]($TimeoutSeconds * 1000 - $sw.ElapsedMilliseconds))
            $done = $false
            try { $done = [bool]$s.StdinTask.Wait($leftMs) } catch { $done = $true }
            if (-not $done) { $stdinTimedOut = $true }
            else {
                if (-not $s.StdinError -and ($s.StdinTask.IsFaulted -or $s.StdinTask.IsCanceled)) {
                    $why = if ($s.StdinTask.Exception) { $s.StdinTask.Exception.GetBaseException().Message } else { 'cancelled' }
                    $s.StdinError = "stdin write failed: $why"
                }
                try { $proc.StandardInput.Close() }
                catch { if (-not $s.StdinError) { $s.StdinError = "stdin write failed: closing stdin: $($_.Exception.Message)" } }
            }
        }
        $leftMs = [Math]::Max(0, [int]($TimeoutSeconds * 1000 - $sw.ElapsedMilliseconds))
        # Gate PR-b r1 #2: a process whose exit is only observed after the bound is not a success.
        $exitedInTime = (-not $s.KillAttempted) -and (-not $stdinTimedOut) -and $proc.WaitForExit($leftMs)
        if ($exitedInTime) { try { if ($proc.ExitTime.ToUniversalTime() -gt $callDeadline) { $exitedInTime = $false } } catch { } }
        if (-not $exitedInTime) {
            $result.timedOut = $true
            if ($s.KillAttempted -and $s.KillConfirmed) { $result.killConfirmed = $true }
            else {
                try { $proc.Kill($true) } catch { }
                $result.killConfirmed = [bool]$proc.WaitForExit($KillGraceMs)
            }
            $sw.Stop()
            $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
            if (-not $result.killConfirmed) { & $Log "KILL-UNCONFIRMED pid=$($result.pid) label=$Label status=$($s.Status) marker_written=$($s.MarkerWritten)" }
            # Gate PR-b r1 #5: the wording is built from the final results. killConfirmed means the
            # ROOT process exited; descendant cleanup is not verified and is not claimed.
            $rootWord = if ($result.killConfirmed) { 'kill requested, root process exit confirmed' } else { 'kill requested, root process exit NOT confirmed' }
            & $Log "TIMEOUT label=$Label elapsed=$($result.elapsedSec)s pid=$($result.pid) (bound ${TimeoutSeconds}s, $rootWord)"
            $markerWord = if ($s.MarkerWritten) { 'the update marker was written and verified' } else { "the update marker was NOT written ($($s.MarkerError))" }
            $result.error = if ($s.Status -eq 'kill-unconfirmed') { "timed out before the process became visible; $rootWord after one more ${KillGraceMs}ms wait; $markerWord" } else { "timed out after ${TimeoutSeconds}s ($rootWord)" }
            if ($s.StdinError) { $result.error = "$($result.error); $($s.StdinError)" }
            $got = Get-DaemonPythonFinishedStreams -StdoutTask $s.StdoutTask -StderrTask $s.StderrTask -GraceMs $KillGraceMs
            $result.stdout = $got.Stdout; $result.stderr = $got.Stderr
            # Gate PR-b r2 #3: on a timeout, cleanup is confirmed only when the root exit is confirmed
            # AND both output streams closed (pinned by tests/Test-DaemonPython.ps1 "bounded: timeout
            # with an inherited pipe -> cleanup unconfirmed").
            $result.cleanupConfirmed = Get-DaemonTimeoutCleanupConfirmed -KillConfirmed $result.killConfirmed -StreamsClosed $got.AllDone
            if (-not $got.AllDone) {
                & $Log "STREAMS-UNCLOSED label=$Label pid=$($result.pid) after timeout cleanup=unconfirmed"
                $result.error = "$($result.error); output streams did not close within ${KillGraceMs}ms, a descendant may still hold them and was NOT killed (cleanup unconfirmed)"
            }
            return $result
        }
        $result.code = $proc.ExitCode
        $streamsDone = $false
        try { $streamsDone = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($s.StdoutTask, $s.StderrTask), $KillGraceMs) }
        catch { $streamsDone = $false }
        $sw.Stop()
        $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
        if (-not $streamsDone) {
            $result.cleanupConfirmed = $false
            & $Log "STREAMS-UNCLOSED label=$Label pid=$($result.pid) exit=$($result.code) cleanup=unconfirmed"
            $result.error = "process exited $($result.code) but its output streams did not close within ${KillGraceMs}ms; a descendant may still hold them and was NOT killed (cleanup unconfirmed)"
            $got = Get-DaemonPythonFinishedStreams -StdoutTask $s.StdoutTask -StderrTask $s.StderrTask -GraceMs 0
            $result.stdout = $got.Stdout; $result.stderr = $got.Stderr
            return $result
        }
        $result.stdout = $s.StdoutTask.Result
        $result.stderr = $s.StderrTask.Result
        # Gate PR-b r1 #3: a child that did not receive its whole input is not a success, whatever
        # its exit code and output.
        if ($s.StdinError) {
            & $Log "STDIN-FAILED label=$Label pid=$($result.pid) exit=$($result.code)"
            $result.error = $s.StdinError
            return $result
        }
        $result.ok = $true
        return $result
    }
    finally {
        try { if (-not $proc.HasExited) { $proc.Kill($true) } } catch { }
        try { $proc.StandardInput.Close() } catch { }
        $proc.Dispose()
    }
}
