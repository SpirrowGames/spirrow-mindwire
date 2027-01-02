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
# **Lock, liveness and the deploy SHA** (PR-b2w, Bohr r11; see deploy/DaemonPython.ps1 "THE RULES"):
#
# - The whole run holds the checkout lock. Busy -> `deferred`, nothing read or changed.
# - Before the first change (ff or `uv sync --locked`): a live daemon python/pythonw, or one that
#   cannot be told apart, or a process list that cannot be read -> `deferred`, nothing changed.
# - `state\deployed-sha.json` is written only when HEAD == the target captured from
#   `refs/remotes/origin/main`, both 40 hex, after `uv sync --locked` (when one ran) and the checks
#   passed, inside the lock. That record is the SHA Start-DaemonPython checks every launch against,
#   so while HEAD differs from it (a failed update), every launch is refused.
# - HEAD == target but the record missing or different (first run, or a run whose sync failed):
#   `uv sync --locked` runs whatever the deps hash says, then the checks, then the record; `current`
#   only once it is written.
# - Before `uv sync --locked` runs on a HEAD the record already names (deps hash changed, or
#   `venv-sync.json` missing), the record is withdrawn (`deployed_sha: null`), so a sync that fails
#   or stops partway leaves no valid deploy SHA and every launch is refused until a run passes.
# - No update marker yet (PR-b2b): the record is the only launch block this script writes.
#
#   {"status":"deferred","branch":"main","reason":"daemon python still running (pids 123)"}

param(
    # Where the last successful sync's deps_hash is recorded. The wrapper passes its own
    # state\venv-sync.json; a hand-run falls back to the same file under the data root.
    [string]$StatePath = '',
    # The uv executable. A parameter only so tests/Test-SyncRepo.ps1 can substitute a stub.
    [string]$Uv = 'uv',
    # Data root (holds state\daemon-update.json, deployed-sha.json, pycache). Default: as the wrapper.
    [string]$DataDir = '',
    # Recovery step 3 — see the header.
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
function Get-LivenessBlock {
    $live = Get-DaemonPythonLiveness -Layout $layout -Lister $lister
    if (-not $live.Ok) { return "cannot read the process list ($(Get-OneLine "$($live.Error)")) - not changing the checkout" }
    if (@($live.Daemon).Count) { return "daemon python still running (pids $(@($live.Daemon) -join ', '))" }
    if (@($live.Unknown).Count) { return "python processes that cannot be told apart from the daemon's (pids $(@($live.Unknown) -join ', '); ExecutablePath or CommandLine unreadable)" }
    return $null
}


$lock = Enter-DaemonCheckoutLock -TimeoutMs $LockTimeoutMs -Name $MutexName
if ($null -eq $lock) {
    Write-Result @{ status = 'deferred'; branch = $null; reason = 'the checkout lock is busy (a daemon python is starting or another sync runs)' }
}
try {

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
# Gate PR-b2 r1 #4: the full ref (never a tag named origin/main), validated, used for ancestry and merge.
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

# Bohr r11: a missing or different deploy record means the last update did not finish (or this is the
# first run): re-sync and re-check before recording, whatever the deps hash says.
$recordedAtStart = Get-DeployedSha -Layout $layout
$needRecord = ($recordedAtStart -cne $target)

if ($needGit -or $needDeps -or $needRecord) {
    $block = Get-LivenessBlock
    if ($block) { Write-Result @{ status = 'deferred'; branch = $branch; reason = $block } }

    $gitResult = @{ status = "current"; branch = $branch; head = $before.Substring(0, 7) }
    if ($needGit) {
        # Gate r1 #2 (PR-a): ff to the SHA captured above, not to whatever origin/main names by now,
        # so a fetch landing between the capture and the merge cannot make HEAD differ from $target.
        $countResult = Invoke-Git @('rev-list', '--count', "HEAD..$target")
        $commits = if ($countResult.Ok) { [int]$countResult.Output } else { $null }
        $merge = Invoke-Git @('merge', '--ff-only', $target)
        if (-not $merge.Ok) {
            Write-Result @{ status = "failed"; branch = $branch; reason = "ff-only merge failed: $(Get-OneLine $merge.Output)" }
        }
        $after = (Invoke-Git @('rev-parse', 'HEAD')).Output
        $gitResult = @{ status = "updated"; branch = $branch; from = $before.Substring(0, 7); to = $after.Substring(0, 7); commits = $commits }
    }
    $head = (Invoke-Git @('rev-parse', 'HEAD')).Output
    $depsHash = Get-DepsHash
    $syncedDeps = $false
    $failure = $null
    if ($head -cne $target) { $failure = "HEAD $head is not the captured target $target after the merge" }
    # Bohr r11: when manifests exist, the deploy SHA is recorded only after a `uv sync --locked` in
    # this same run succeeded. A checkout without pyproject.toml/uv.lock ($depsHash null) has no
    # venv sync to run: it is recorded after the readiness and import checks alone.
    # Gate #791 r2 #1: the sync decision is taken once, from one read of the deps record, and the
    # withdrawal and the uv run both follow it, so they cannot disagree on a flaky read.
    $runSync = (-not $failure -and $null -ne $depsHash -and ($needRecord -or $depsHash -ne (Get-RecordedDepsHash -Path $StatePath)))
    $withdrawFailed = $false
    $withdrawn = $false
    if ($runSync) {
        # Gate #791 r1 #1: a record that already authorizes HEAD is withdrawn before uv touches the
        # venv, so a sync that fails (or stops) leaves no valid deploy SHA and Start-DaemonPython
        # refuses until a later run passes every check and records it again.
        # Pinned by tests/Test-SyncRepo.ps1 "same-HEAD failed sync -> record withdrawn".
        if ((Get-DeployedSha -Layout $layout) -ceq $head) {
            try {
                Write-DaemonJsonAtomic -Path $layout.DeployedShaPath -Object ([ordered]@{
                        deployed_sha = $null; withdrawn_sha = $head
                        withdrawn_at = (Get-Date).ToUniversalTime().ToString('o')
                        reason = 'uv sync --locked started on this HEAD; re-recorded only after it and the checks pass'
                    })
                $withdrawn = $true
            }
            catch {
                # Gate #791 r2 #2: the old record may still stand, so this reason does not claim otherwise.
                $failure = "could not withdraw the deploy record before 'uv sync --locked': $($_.Exception.Message) - uv was skipped; the existing deploy record for $head may still authorize launches"
                $withdrawFailed = $true
            }
        }
    }
    if ($runSync -and -not $failure) {
        $sync = Invoke-Uv @('sync', '--locked')
        if ($sync.Code -ne 0) { $failure = "'uv sync --locked' failed (exit $($sync.Code)): $($sync.Output)" }
        else { $syncedDeps = $true }
    }
    if (-not $failure) {
        $why = Test-ReadyAndImport -Sha $head
        if ($why) { $failure = $(if ($syncedDeps) { "'uv sync --locked' exited 0 but $why" } else { $why }) }
    }
    if ($failure) {
        # Gate #791 r3 #1: the reason states the record's state only as far as this run knows it. A
        # record that named this HEAD (at the start or now) and was not withdrawn may still authorize
        # launches; only then is "not recorded" left out.
        # Pinned by tests/Test-SyncRepo.ps1 "authorized HEAD, checks fail -> reason says the record may stand".
        $mayStand = (-not $withdrawn) -and (($recordedAtStart -ceq $head) -or ((Get-DeployedSha -Layout $layout) -ceq $head))
        $reason = if ($withdrawFailed) { $failure }
        elseif ($mayStand) { "$failure - the existing deploy record for $head was not withdrawn and may still authorize launches" }
        elseif ($withdrawn) { "$failure - the deploy record for $head was withdrawn; launches are refused until a run passes" }
        else { "$failure - the deploy SHA is not recorded" }
        $result = @{ status = "failed"; branch = $branch; reason = $reason }
        if ($null -ne $depsHash) { $result.deps_hash = $depsHash }
        if ($gitResult.status -eq 'updated') {
            $result.from = $gitResult.from; $result.to = $gitResult.to
            $result.reason = "pulled, but $($result.reason)"
        }
        Write-Result $result
    }
    if ($syncedDeps) {
        # Gate PR-b r1 #7: a deps record that cannot be written fails, the deploy SHA not recorded.
        try { Save-DepsHash -Path $StatePath -Hash $depsHash }
        catch {
            # Gate #791 r1 #2: every failure of this step carries deps_hash, for the alert dedup key.
            Write-Result @{ status = 'failed'; branch = $branch; deps_hash = $depsHash
                reason = "checked $head but could not record the deps hash: $($_.Exception.Message) - the deploy SHA is not recorded" }
        }
    }
    # Gate r1 #2: success is reported only once the record is written.
    $recorded = $false
    $recordError = 'Save-DeployedSha refused (HEAD is not the 40-hex target)'
    try { $recorded = [bool](Save-DeployedSha -Layout $layout -Head $head -Target $target) }
    catch { $recordError = "$($_.Exception.Message)" }
    if (-not $recorded) {
        $result = @{ status = 'failed'; branch = $branch; reason = "checked $head but could not record it as deployed: $recordError" }
        if ($null -ne $depsHash) { $result.deps_hash = $depsHash }
        Write-Result $result
    }
    $gitResult.synced_deps = $syncedDeps
    $gitResult.recorded_sha = $true
    Add-PycacheUsage $gitResult
    Write-Result $gitResult
}

# Nothing to change: HEAD, deps and the deploy record already agree.
$gitResult = @{ status = "current"; branch = $branch; head = $before.Substring(0, 7); synced_deps = $false }
Add-PycacheUsage $gitResult
Write-Result $gitResult

}
finally { Exit-DaemonCheckoutLock $lock }
