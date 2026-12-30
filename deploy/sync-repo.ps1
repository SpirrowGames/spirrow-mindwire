#!/usr/bin/env pwsh
# deploy/sync-repo.ps1 — fast-forward the daemon's own checkout to origin/main, and say what it did.
#
# Why this exists: merging a PR did not deploy it. The scheduled task runs the loop
# from this checkout, and nothing pulled it, so the loop kept running whatever commit the working
# tree happened to sit on. The gap is invisible from both ends — GitHub shows the fix merged, the
# task history shows exit 0 — and the only way to notice was to compare `git log` against
# `origin/main` by hand.
#
# Deploying merged `main` needs no separate approval: `main` only advances through a human's Tier-C
# merge, so the decision has already been made by the time this script can see it. What this adds is
# delivery, not authority.
#
# **Structured output, no side effects on the caller's decisions.** Like scripts/thread_heads.py and
# scripts/loop_control.py, this prints one JSON object on stdout and lets the caller decide what is
# worth logging or notifying. That keeps notification policy in one place (the sweep wrapper) instead
# of duplicating a webhook here.
#
#   {"status":"updated","branch":"main","from":"b79a698","to":"3ec2290","commits":2,"synced_deps":true}
#   {"status":"current","branch":"main","head":"b79a698"}
#   {"status":"skipped","branch":"fix/foo","reason":"not on main - a human is working on this checkout"}
#
# The emitted strings are ASCII on purpose: this JSON crosses a process boundary into the wrapper and
# on into a Discord message, and a stray em dash came back as `?` when it did.
#   {"status":"blocked","branch":"main","reason":"tracked files are modified locally"}
#   {"status":"failed","branch":"main","reason":"fetch failed: ..."}
#
# `status` is the whole contract. Exit code is 0 whenever a verdict was reached (including `blocked`
# and `failed`) and non-zero only when this script could not run at all — the caller must not treat
# "the sync failed" as "the sweep failed", or one unreachable GitHub would stop the loop entirely.
#
# What each non-happy status means, and why none of them pull anyway:
#
# - `skipped` — HEAD is not `main`. Someone is working on this checkout; yanking their branch out
#   from under them is worse than running slightly stale code, and it would also destroy work in
#   progress. The caller still reports it, because "the loop host is running a feature branch" is
#   exactly the fact that otherwise goes unnoticed for days.
# - `blocked` — tracked files are modified, or the branch has diverged from origin. Both mean a
#   fast-forward would either lose work or is impossible. Fail loud, change nothing.
# - `failed` — the fetch or the merge itself errored (network, auth, proxy). Keep running the code we
#   have; it is known-good, just possibly old.
#
# Untracked files never block: the live host deliberately carries untracked working notes
# (`spec/loop-autonomy-control.md`), and a fast-forward cannot conflict with them.
#
# **The venv is synced here and nowhere else** (T-composer-entrypoint-missing-drops-decision-cards
# D-2'; T-daemon-venv-editable-install-points-at-slot r14). Every daemon Python is started by
# deploy/DaemonPython.ps1's Start-DaemonPython from `.venv\Scripts\python.exe` directly, never
# through `uv run`, so nothing else can re-sync the venv:
#
# - Trigger: `deps_hash` (SHA-256 over `pyproject.toml` + `uv.lock`) differs from the hash recorded
#   by the last SUCCESSFUL sync in -StatePath (default `<data_dir>/state/venv-sync.json`).
# - `uv sync --locked`, never a bare `uv sync`. A bare sync may rewrite `uv.lock` here, and a
#   modified tracked file blocks every later deploy (`blocked` above). `--locked` refuses a lock
#   that does not match `pyproject.toml` and changes nothing, so the fix is a commit, made where
#   commits are made. (`--frozen` was rejected: it installs a stale lock and reports success.)
# - Success = exit 0 AND Test-DaemonImportReady passes for the new HEAD AND the two modules the
#   wrapper launches import through the checked interpreter (`spirrow_mindwire.loop_runner`,
#   `spirrow_mindwire.decision_request.cli`).
# - Every failure of this step reports `status=failed` with `deps_hash`; the wrapper keys its alert
#   dedup on that hash, not on uv's message text.
#
# **Lock, liveness and the update marker** (see deploy/DaemonPython.ps1 "THE RULES" 5 and 6):
#
# - The whole run holds the checkout lock. Busy -> `deferred`, nothing read or changed.
# - `state\daemon-update.json` present -> `deferred` with `update_marker_present: true`. Nothing
#   clears it on its own: a person follows "Update marker recovery" in deploy/DaemonPython.ps1 and
#   runs this script with -ClearUpdateMarker.
# - Before the first change (ff or `uv sync --locked`): a live daemon python/pythonw, or one that
#   cannot be told apart, or a process list that cannot be read -> `deferred`, nothing changed.
# - The marker is written right before that first change and removed only when the change, the
#   readiness check, the import check and the records all succeeded. Any failure after it is
#   written leaves it in place (a failed uv sync no longer retries on its own: a partly updated venv
#   must not run). A run that changes nothing writes no marker.
# - `state\deployed-sha.json` is written only when HEAD == the target, both 40 hex, after the
#   checks passed. That record is the SHA Start-DaemonPython checks every launch against.
#
#   {"status":"deferred","branch":"main","reason":"daemon python still running (pids 123)"}
#   {"status":"deferred","update_marker_present":true,"marker":{...},"reason":"..."}
#
# -ClearUpdateMarker (a person runs it, step 3 of the recovery): under the lock, requires the marker
# to exist and be readable, no live daemon python, HEAD == the recorded deploy SHA or the local
# `origin/main` (no fetch) and clean, `uv sync --locked` exit 0, Test-DaemonImportReady for HEAD and
# the import check. Then records deps_hash, records the SHA only when HEAD == origin/main, and
# removes the marker. Prints {"status":"cleared",...} and exits 0, or {"status":"refused",...} and
# exits 1 having changed nothing it did not have to (a refused run after `uv sync` keeps the marker).

param(
    # Where the last successful sync's deps_hash is recorded. The wrapper passes its own
    # state\venv-sync.json; a hand-run falls back to the same file under the data root.
    [string]$StatePath = '',
    # The uv executable. A parameter only so tests/Test-SyncRepo.ps1 can substitute a stub.
    [string]$Uv = 'uv',
    # Data root (holds state\daemon-update.json, deployed-sha.json, pycache). Default: as the wrapper.
    [string]$DataDir = '',
    # Recovery step 3 — see the header.
    [switch]$ClearUpdateMarker,
    # Test seams. The mutex name lets the tests avoid the host's real lock; the process list file
    # (JSON array of {Name, ProcessId, ExecutablePath, CommandLine}, or the word THROW) stands in
    # for Win32_Process.
    [string]$MutexName = '',
    [string]$ProcessListPath = '',
    [int]$LockTimeoutMs = 60000
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'DaemonPython.ps1')

$script:ExitCode = 0
function Write-Result {
    param([hashtable]$Result)
    $Result | ConvertTo-Json -Compress -Depth 5
    exit $script:ExitCode
}

# Obj-1-8 (Bohr DECIDED, PR-b): the per-SHA pycache size is read inside the checkout lock, right
# after the deployed-SHA record is updated, read-only. A measurement failure is a notice in the
# result only; it never changes the sync outcome, and nothing is ever deleted.
function Add-PycacheUsage {
    param([hashtable]$Result)
    try {
        $usage = Get-DaemonPycacheUsage -Layout $layout
        $Result.pycache_bytes = $usage.Bytes
        $Result.pycache_sha_dirs = $usage.ShaDirs
    }
    catch { $Result.pycache_notice = "pycache size not measured: $($_.Exception.Message)" }
}

# `git -C` throughout: this script must not depend on, or change, the caller's working directory.
function Invoke-Git {
    param([string[]]$GitArgs)
    $out = & git -C $repoRoot @GitArgs 2>&1
    return [pscustomobject]@{
        Ok     = ($LASTEXITCODE -eq 0)
        Output = (($out | ForEach-Object { "$_" }) -join "`n").Trim()
    }
}

# git's failure text is several lines ("fatal: …" + "Please make sure you have…"). A `reason` ends up
# in a Discord message and a log line, so it is flattened to one line here rather than at each site.
function Get-OneLine {
    param([string]$Text)
    return (($Text -replace "\r?\n", " ") -replace "\s{2,}", " ").Trim()
}

if (-not (Test-Path -LiteralPath (Join-Path $repoRoot ".git"))) {
    Write-Error "not a git checkout: $repoRoot"
    exit 2
}

if (-not $DataDir) {
    $DataDir = if ($env:MINDWIRE_PATHS__DATA_DIR) { $env:MINDWIRE_PATHS__DATA_DIR } else { Join-Path $HOME "spirrow-mindwire-data" }
}
if (-not $StatePath) { $StatePath = Join-Path $DataDir "state/venv-sync.json" }
if (-not $MutexName) { $MutexName = $DaemonCheckoutMutexName }
$layout = Get-DaemonLayout -CheckoutRoot $repoRoot -DataDir $DataDir

# uv must sync THIS checkout's .venv, whatever the caller's environment selected.
Remove-DaemonVenvEnv -VenvRoot $layout.Venv

$lister = if ($ProcessListPath) {
    { $t = Get-Content -LiteralPath $ProcessListPath -Raw -Encoding utf8
        if ($t.Trim() -eq 'THROW') { throw 'process list unavailable (test)' }
        @($t | ConvertFrom-Json) }
} else { { Get-DaemonProcessRows } }

# SHA-256 over pyproject.toml + uv.lock: each file's SHA-256, prefixed with its name, in a fixed
# order, joined with newlines and hashed again. $null when neither file exists (nothing to sync).
function Get-DepsHash {
    $parts = @()
    $present = 0
    foreach ($name in @('pyproject.toml', 'uv.lock')) {
        $path = Join-Path $repoRoot $name
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $present++
            $parts += "${name}:$((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant())"
        }
        else { $parts += "${name}:<missing>" }
    }
    if ($present -eq 0) { return $null }
    $bytes = [System.Text.Encoding]::UTF8.GetBytes(($parts -join "`n"))
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { return (($sha.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') }) -join '') }
    finally { $sha.Dispose() }
}

# The deps_hash of the last successful sync, or $null ("sync again").
function Get-RecordedDepsHash {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try {
        $rec = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json
        if ($rec -and $rec.deps_hash) { return [string]$rec.deps_hash }
    }
    catch { }
    return $null
}

function Save-DepsHash {
    param([string]$Path, [string]$Hash)
    Write-DaemonJsonAtomic -Path $Path -Object ([ordered]@{ deps_hash = $Hash; synced_at = (Get-Date).ToUniversalTime().ToString('o') })
}

function Invoke-Uv {
    param([string[]]$UvArgs)
    Push-Location $repoRoot
    try {
        $out = & $Uv @UvArgs 2>&1
        $code = $LASTEXITCODE
    }
    finally { Pop-Location }
    return [pscustomobject]@{ Code = $code; Output = (Get-OneLine (($out | ForEach-Object { "$_" }) -join ' ')) }
}

# The modules the wrappers launch, imported through the checked interpreter with the shared args.
function Test-LaunchedModulesImport {
    param([string]$Sha)
    $argv = @(Get-DaemonPythonArgs -Layout $layout -Sha $Sha) + @('-c', 'import spirrow_mindwire.loop_runner, spirrow_mindwire.decision_request.cli')
    $r = Invoke-DaemonProcessCaptured -FilePath $layout.Python -Arguments $argv -WorkingDirectory $repoRoot -TimeoutSeconds 300
    if ($r.Ok) { return $null }
    return "the launched modules do not import: $(Get-OneLine "$($r.Error)")"
}

# Readiness + import for $Sha. $null on success, else the reason.
function Test-ReadyAndImport {
    param([string]$Sha)
    $check = Test-DaemonImportReady -Layout $layout -ExpectedSha $Sha
    if (-not $check.Ok) { return "readiness check failed at the $($check.Stage) stage: $(Get-OneLine $check.Reason)" }
    return Test-LaunchedModulesImport -Sha $Sha
}

# $null when nothing daemon-owned is alive and the list was readable; else the reason.
# Gate PR-b2 r1 #5: remove the update marker and confirm it is gone. Returns $null on success, or
# the reason it could not be removed (a terminating delete error is caught, never escapes the verdict).
function Remove-UpdateMarkerChecked {
    try { Clear-DaemonUpdateMarker -Layout $layout }
    catch { return "the update marker could not be removed: $($_.Exception.Message) - it is kept" }
    $after = $null
    try { $after = Get-DaemonUpdateMarker -Layout $layout }
    catch { return "the update marker's absence could not be confirmed: $($_.Exception.Message)" }
    if ($after.Present) { return 'the update marker is still present after removal' }
    return $null
}

function Get-LivenessBlock {
    $live = Get-DaemonPythonLiveness -Layout $layout -Lister $lister
    if (-not $live.Ok) { return "cannot read the process list ($(Get-OneLine "$($live.Error)")) - not changing the checkout" }
    if (@($live.Daemon).Count) { return "daemon python still running (pids $(@($live.Daemon) -join ', '))" }
    if (@($live.Unknown).Count) { return "python processes that cannot be told apart from the daemon's (pids $(@($live.Unknown) -join ', '); ExecutablePath or CommandLine unreadable)" }
    return $null
}

$recovery = 'see "Update marker recovery" in deploy/DaemonPython.ps1'

$lock = Enter-DaemonCheckoutLock -TimeoutMs $LockTimeoutMs -Name $MutexName
if ($null -eq $lock) {
    if ($ClearUpdateMarker) { $script:ExitCode = 1; Write-Result @{ status = 'refused'; reason = 'the checkout lock is busy - try again' } }
    Write-Result @{ status = 'deferred'; branch = $null; reason = 'the checkout lock is busy (a daemon python is starting or another sync runs)' }
}
try {

# --- -ClearUpdateMarker (recovery step 3) ----------------------------------------------------------
if ($ClearUpdateMarker) {
    $script:ExitCode = 1
    $marker = Get-DaemonUpdateMarker -Layout $layout
    if (-not $marker.Present) { Write-Result @{ status = 'refused'; reason = 'no update marker; nothing to clear' } }
    if (-not $marker.Readable) {
        Write-Result @{ status = 'refused'; update_marker_present = $true
            reason = "the update marker is unreadable (corrupt) - it is kept; stop the recovery steps and investigate by hand ($recovery)" }
    }
    $refuse = { param($why) Write-Result @{ status = 'refused'; update_marker_present = $true; marker = $marker.Content; reason = $why } }
    $block = Get-LivenessBlock
    if ($block) { & $refuse $block }
    $branchR = Invoke-Git @('rev-parse', '--abbrev-ref', 'HEAD')
    if (-not $branchR.Ok -or $branchR.Output -cne 'main') { & $refuse "checkout is not on main ($(Get-OneLine $branchR.Output))" }
    $headR = Invoke-Git @('rev-parse', 'HEAD')
    $head = $headR.Output
    if (-not $headR.Ok -or -not (Test-DaemonSha $head)) { & $refuse "cannot read a 40-hex HEAD ($(Get-OneLine $head))" }
    $originR = Invoke-Git @('rev-parse', '--verify', '--quiet', 'refs/remotes/origin/main')
    $originMain = if ($originR.Ok) { $originR.Output } else { $null }
    $recorded = Get-DeployedSha -Layout $layout
    if ($head -cne $recorded -and $head -cne $originMain) {
        & $refuse "HEAD $head is neither the recorded deploy SHA ($recorded) nor the local origin/main ($originMain)"
    }
    $dirty = Invoke-Git @('status', '--porcelain', '--untracked-files=no')
    if (-not $dirty.Ok -or $dirty.Output) { & $refuse "the checkout is not clean: $(Get-OneLine $dirty.Output)" }
    $depsHash = Get-DepsHash
    $sync = Invoke-Uv @('sync', '--locked')
    if ($sync.Code -ne 0) { & $refuse "'uv sync --locked' failed (exit $($sync.Code)): $($sync.Output)" }
    $why = Test-ReadyAndImport -Sha $head
    if ($why) { & $refuse $why }
    # Gate PR-b r1 #6/#7: a record that cannot be written refuses (marker kept, structured JSON);
    # a refused save is only acceptable when HEAD is already the persisted deploy SHA.
    $recordedSha = $false
    try {
        if ($null -ne $depsHash) { Save-DepsHash -Path $StatePath -Hash $depsHash }
        $recordedSha = [bool](Save-DeployedSha -Layout $layout -Head $head -Target $originMain)
    }
    catch { & $refuse "could not write the deploy records: $($_.Exception.Message) - the update marker is kept" }
    if (-not $recordedSha -and (Get-DeployedSha -Layout $layout) -cne $head) {
        & $refuse "HEAD $head could not be recorded as the deploy SHA and is not the persisted one - the update marker is kept"
    }
    # Gate PR-b2 r1 #5: a marker that cannot be removed (or is still there) refuses, structured.
    $clearWhy = Remove-UpdateMarkerChecked
    if ($clearWhy) { & $refuse "the deploy records are written but $clearWhy" }
    $script:ExitCode = 0
    Write-Result @{ status = 'cleared'; head = $head; recorded_sha = $recordedSha
        reason = $(if ($recordedSha) { 'HEAD is origin/main; recorded as the deploy SHA' } else { 'HEAD is the recorded deploy SHA; the next sync fast-forwards' }) }
}

# --- normal run -----------------------------------------------------------------------------------
$marker = Get-DaemonUpdateMarker -Layout $layout
if ($marker.Present) {
    Write-Result @{ status = 'deferred'; branch = $null; update_marker_present = $true; marker = $marker.Content
        reason = "an earlier update did not finish (state/daemon-update.json is present); nothing starts or syncs until a person recovers - $recovery" }
}

$branchResult = Invoke-Git @('rev-parse', '--abbrev-ref', 'HEAD')
if (-not $branchResult.Ok) {
    Write-Result @{ status = "failed"; branch = $null; reason = "cannot read HEAD: $(Get-OneLine $branchResult.Output)" }
}
$branch = $branchResult.Output

# Gate PR-b2 r1 #3: case-sensitive, like the recovery path; a branch named 'Main' is not main.
if ($branch -cne 'main') {
    Write-Result @{
        status = "skipped"; branch = $branch
        reason = "not on main - a human is working on this checkout"
    }
}

# Tracked modifications only. Untracked files are expected on the live host and cannot block a
# fast-forward (untracked files under src/ do stop the readiness check, which says so).
$dirty = Invoke-Git @('status', '--porcelain', '--untracked-files=no')
if (-not $dirty.Ok) {
    Write-Result @{ status = "failed"; branch = $branch; reason = "cannot read status: $(Get-OneLine $dirty.Output)" }
}
if ($dirty.Output) {
    Write-Result @{
        status = "blocked"; branch = $branch
        reason = "tracked files are modified locally: $(($dirty.Output -split "`n") -join '; ')"
    }
}

$fetch = Invoke-Git @('fetch', 'origin', 'main', '--quiet')
if (-not $fetch.Ok) {
    Write-Result @{ status = "failed"; branch = $branch; reason = "fetch failed: $(Get-OneLine $fetch.Output)" }
}

$before = (Invoke-Git @('rev-parse', 'HEAD')).Output
# Gate PR-b2 r1 #4: the full ref name, so a local tag named origin/main can never be the target;
# the captured SHA is validated and used for the ancestry check and the merge alike.
$targetR = Invoke-Git @('rev-parse', '--verify', '--quiet', 'refs/remotes/origin/main')
if (-not $targetR.Ok -or -not (Test-DaemonSha $targetR.Output)) {
    Write-Result @{ status = "failed"; branch = $branch; reason = "cannot resolve refs/remotes/origin/main to a 40-hex SHA: $(Get-OneLine $targetR.Output)" }
}
$target = $targetR.Output
$needGit = ($before -ne $target)
if ($needGit) {
    # Refuse anything that is not a pure fast-forward. A diverged checkout means someone committed
    # here; merging or resetting would be this script inventing a resolution nobody asked for.
    $ff = Invoke-Git @('merge-base', '--is-ancestor', 'HEAD', $target)
    if (-not $ff.Ok) {
        Write-Result @{
            status = "blocked"; branch = $branch
            reason = "local main has diverged from origin/main - not a fast-forward"
        }
    }
}
$depsBefore = Get-DepsHash
$needDeps = ($null -ne $depsBefore -and $depsBefore -ne (Get-RecordedDepsHash -Path $StatePath))

if ($needGit -or $needDeps) {
    $block = Get-LivenessBlock
    if ($block) { Write-Result @{ status = 'deferred'; branch = $branch; reason = $block } }

    # From here on every failure leaves the marker in place.
    Set-DaemonUpdateMarker -Layout $layout -Target $target -Phase $(if ($needGit) { 'ff' } else { 'deps' })
    $gitResult = @{ status = "current"; branch = $branch; head = $before.Substring(0, 7) }
    if ($needGit) {
        # Gate r1 #2 (PR-a): ff to the SHA captured above, not to whatever origin/main names by now,
        # so a fetch landing between the capture and the merge cannot make HEAD differ from $target.
        $countResult = Invoke-Git @('rev-list', '--count', "HEAD..$target")
        $commits = if ($countResult.Ok) { [int]$countResult.Output } else { $null }
        $merge = Invoke-Git @('merge', '--ff-only', $target)
        if (-not $merge.Ok) {
            Write-Result @{ status = "failed"; branch = $branch; update_marker_present = $true
                reason = "ff-only merge failed: $(Get-OneLine $merge.Output) - the update marker is kept; $recovery" }
        }
        $after = (Invoke-Git @('rev-parse', 'HEAD')).Output
        $gitResult = @{ status = "updated"; branch = $branch; from = $before.Substring(0, 7); to = $after.Substring(0, 7); commits = $commits }
    }
    $head = (Invoke-Git @('rev-parse', 'HEAD')).Output
    $depsHash = Get-DepsHash
    $syncedDeps = $false
    $failure = $null
    if ($head -cne $target) { $failure = "HEAD $head is not the captured target $target after the merge" }
    if (-not $failure -and $null -ne $depsHash -and $depsHash -ne (Get-RecordedDepsHash -Path $StatePath)) {
        Set-DaemonUpdateMarker -Layout $layout -Target $target -Phase 'deps'
        $sync = Invoke-Uv @('sync', '--locked')
        if ($sync.Code -ne 0) { $failure = "'uv sync --locked' failed (exit $($sync.Code)): $($sync.Output)" }
        else { $syncedDeps = $true }
    }
    if (-not $failure) {
        $why = Test-ReadyAndImport -Sha $head
        if ($why) { $failure = $(if ($syncedDeps) { "'uv sync --locked' exited 0 but $why" } else { $why }) }
    }
    if ($failure) {
        $result = @{ status = "failed"; branch = $branch; update_marker_present = $true
            reason = "$failure - the update marker is kept; $recovery" }
        if ($null -ne $depsHash) { $result.deps_hash = $depsHash }
        if ($gitResult.status -eq 'updated') {
            $result.from = $gitResult.from; $result.to = $gitResult.to
            $result.reason = "pulled, but $($result.reason)"
        }
        Write-Result $result
    }
    if ($syncedDeps) {
        # Gate PR-b r1 #7: a deps record that cannot be written fails with the marker kept.
        try { Save-DepsHash -Path $StatePath -Hash $depsHash }
        catch {
            Write-Result @{ status = 'failed'; branch = $branch; update_marker_present = $true
                reason = "checked $head but could not record the deps hash: $($_.Exception.Message) - the update marker is kept; $recovery" }
        }
    }
    # Gate r1 #2: the marker is cleared, and success reported, only once the record is written.
    $recorded = $false
    $recordError = 'Save-DeployedSha refused (HEAD is not the 40-hex target)'
    try { $recorded = [bool](Save-DeployedSha -Layout $layout -Head $head -Target $target) }
    catch { $recordError = "$($_.Exception.Message)" }
    if (-not $recorded) {
        Write-Result @{ status = 'failed'; branch = $branch; update_marker_present = $true
            reason = "checked $head but could not record it as deployed: $recordError - the update marker is kept; $recovery" }
    }
    # Gate PR-b2 r1 #5: success only once the marker is verifiably gone.
    $clearWhy = Remove-UpdateMarkerChecked
    if ($clearWhy) {
        Write-Result @{ status = 'failed'; branch = $branch; update_marker_present = $true
            reason = "checked and recorded $head as deployed, but $clearWhy; $recovery" }
    }
    $gitResult.synced_deps = $syncedDeps
    $gitResult.recorded_sha = $true
    Add-PycacheUsage $gitResult
    Write-Result $gitResult
}

# Nothing to change. Record the SHA once it has been checked (first run on this design, or after a
# recovery that left HEAD at the old SHA and has since caught up). Changes nothing on disk but the
# record, so no marker.
$gitResult = @{ status = "current"; branch = $branch; head = $before.Substring(0, 7); synced_deps = $false }
if ((Get-DeployedSha -Layout $layout) -cne $before) {
    $why = Test-ReadyAndImport -Sha $before
    if ($why) { Write-Result @{ status = 'failed'; branch = $branch; reason = "not recording $($before.Substring(0, 7)) as deployed: $why" } }
    $recorded = $false
    $recordError = 'Save-DeployedSha refused (HEAD is not the 40-hex target)'
    try { $recorded = [bool](Save-DeployedSha -Layout $layout -Head $before -Target $target) }
    catch { $recordError = "$($_.Exception.Message)" }
    if (-not $recorded) { Write-Result @{ status = 'failed'; branch = $branch; reason = "could not record $($before.Substring(0, 7)) as deployed: $recordError" } }
    $gitResult.recorded_sha = $true
}
Add-PycacheUsage $gitResult
Write-Result $gitResult

}
finally { Exit-DaemonCheckoutLock $lock }
