# Regression guard for deploy/sync-repo.ps1 — the auto-deploy step.
#
# What makes this worth testing: every wrong answer here is quiet. Pull when it should not and a
# human's work-in-progress is yanked out from under a running daemon; refuse when it should not and
# the loop runs stale code while GitHub shows the fix merged and the task history shows exit 0. Both
# look like nothing happening.
#
# The fixture is a git repo built from scratch in a temp directory — NOT this checkout. Depending on
# the real repo's history would make the test hostage to CI clone depth (`actions/checkout` fetches
# one commit by default, so `HEAD~1` would not exist) and would risk a test that mutates the working
# tree it is running from.

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$syncScript = Join-Path $repoRoot "deploy/sync-repo.ps1"
if (-not (Test-Path -LiteralPath $syncScript)) { throw "sync script not found: $syncScript" }

$parseErrors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($syncScript, [ref]$null, [ref]$parseErrors)
if ($parseErrors) {
    $parseErrors | ForEach-Object { Write-Host "PARSE ERROR line $($_.Extent.StartLineNumber): $($_.Message)" }
    throw "deploy/sync-repo.ps1 does not parse"
}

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
    $out = & git -C $Dir -c user.email='test@example.com' -c user.name='test' @GitArgs 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($GitArgs -join ' ') failed in ${Dir}: $out" }
    return (($out | ForEach-Object { "$_" }) -join "`n").Trim()
}

# Runs the script under test inside $work and returns its parsed JSON verdict (plus .exit_code).
# -StatePath, -DataDir, -Uv, -MutexName and -ProcessListPath are always passed: every record lands
# in the fixture, never in the host's data root; uv is a stub; the lock is the test's own; and the
# process list is the fixture's, so this host's real Python processes never decide a check.
function Get-SyncVerdict {
    param([string]$WorkDir, [string[]]$Extra = @())
    $raw = & pwsh -NoProfile -File (Join-Path $WorkDir "deploy/sync-repo.ps1") `
        -StatePath $script:venvStatePath -Uv $script:uvStub -DataDir $script:dataDir `
        -MutexName $script:mutexName -ProcessListPath $script:procList -LockTimeoutMs 2000 @Extra 2>&1
    $code = $LASTEXITCODE
    $json = $raw | ForEach-Object { "$_" } | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1
    if (-not $json) { throw "sync-repo.ps1 produced no JSON. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')" }
    $v = $json | ConvertFrom-Json
    $v | Add-Member -NotePropertyName exit_code -NotePropertyValue $code -Force
    return $v
}

$root = Join-Path ([System.IO.Path]::GetTempPath()) ("mindwire-syncrepo-" + [guid]::NewGuid().ToString('N'))
$origin = Join-Path $root "origin"
$work = Join-Path $root "work"
$script:dataDir = Join-Path $root "data"
$script:venvStatePath = Join-Path $root "data/state/venv-sync.json"
$script:uvLog = Join-Path $root "uv-calls.log"
$script:uvStub = Join-Path $root "uv-stub.ps1"
$script:procList = Join-Path $root "processes.json"
$script:mutexName = "mindwire-test-" + [guid]::NewGuid().ToString('N')
$markerPath = Join-Path $script:dataDir "state/daemon-update.json"
$deployedPath = Join-Path $script:dataDir "state/deployed-sha.json"

# The uv stub: logs each call's argument list as one line and exits with STUB_UV_SYNC_EXIT, printing
# a per-call-varying message on failure (so the dedup-key check proves the key ignores uv's text).
# STUB_UV_SLEEP keeps it running, for the killed-parent tests.
function Reset-UvStub {
    param([int]$SyncExit = 0, [int]$Sleep = 0)
    $env:STUB_UV_SYNC_EXIT = "$SyncExit"
    $env:STUB_UV_SLEEP = "$Sleep"
    if (Test-Path -LiteralPath $script:uvLog) { Remove-Item -LiteralPath $script:uvLog -Force }
}
function Get-UvCalls {
    if (-not (Test-Path -LiteralPath $script:uvLog)) { return , @() }
    return , @(Get-Content -LiteralPath $script:uvLog -Encoding utf8)
}
function Set-Processes { param([string]$Json) Set-Content -LiteralPath $script:procList -Value $Json -Encoding utf8 }
# The deps_hash the script must compute: name-prefixed per-file SHA-256s, joined, hashed again.
function Get-ExpectedDepsHash {
    param([string]$Dir)
    $parts = foreach ($name in @('pyproject.toml', 'uv.lock')) {
        $f = Join-Path $Dir $name
        if (Test-Path -LiteralPath $f) { "${name}:$((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant())" }
        else { "${name}:<missing>" }
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { return (($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes(($parts -join "`n"))) | ForEach-Object { $_.ToString('x2') }) -join '') }
    finally { $sha.Dispose() }
}
function Get-RecordedHash {
    if (-not (Test-Path -LiteralPath $script:venvStatePath)) { return $null }
    return (Get-Content -LiteralPath $script:venvStatePath -Raw | ConvertFrom-Json).deps_hash
}
function Get-RecordedSha {
    if (-not (Test-Path -LiteralPath $deployedPath)) { return $null }
    return (Get-Content -LiteralPath $deployedPath -Raw | ConvertFrom-Json).deployed_sha
}
function Test-Marker { return (Test-Path -LiteralPath $markerPath) }
function Write-Utf8 {
    param([string]$Path, [string]$Text)
    $d = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}
function Add-OriginCommit {
    param([string]$Rel, [string]$Text, [string]$Msg)
    Write-Utf8 (Join-Path $origin $Rel) $Text
    $null = Invoke-Fixture-Git $origin @('add', '-A')
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-m', $Msg)
}
# Starts sync-repo as its own process with uv sleeping, waits until the marker is written and uv
# is running, then tree-kills that pwsh process (Kill($true)). The uv stub runs inside the same pwsh,
# so this establishes only that the marker survives an abrupt end of the update mid uv sync; it does
# NOT model a separate native uv process outliving its parent (gate PR-b r1 #14).
function Invoke-KilledMidSync {
    param([string[]]$Extra = @())
    Reset-UvStub -Sleep 60
    $argList = @('-NoProfile', '-File', (Join-Path $work 'deploy/sync-repo.ps1'), '-StatePath', $script:venvStatePath,
        '-Uv', $script:uvStub, '-DataDir', $script:dataDir, '-MutexName', $script:mutexName,
        '-ProcessListPath', $script:procList, '-LockTimeoutMs', '2000') + $Extra
    # Gate PR-b2 r1 #7: ProcessStartInfo.ArgumentList keeps each argument's boundary, so a temp root
    # with spaces (C:\Users\Jane Doe\...) is passed intact; Start-Process -ArgumentList would join it.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = (Get-Process -Id $PID).Path
    foreach ($a in $argList) { $psi.ArgumentList.Add([string]$a) }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline -and -not ((Get-UvCalls).Count -gt 0)) { Start-Sleep -Milliseconds 200 }
    $sawUv = (Get-UvCalls).Count -gt 0
    try { $p.Kill($true) } catch { }
    $null = $p.WaitForExit(15000)
    Reset-UvStub
    return $sawUv
}

try {
    New-Item -ItemType Directory -Path $origin -Force | Out-Null
    $null = Invoke-Fixture-Git $origin @('init', '--quiet', '-b', 'main')
    Write-Utf8 (Join-Path $origin ".gitignore") ".venv/`n__pycache__/`n"
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/__init__.py") ""
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/loop_runner.py") "OK = 1`n"
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/decision_request/__init__.py") ""
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/decision_request/cli.py") "OK = 1`n"
    Set-Content -LiteralPath (Join-Path $origin "file.txt") -Value "one" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('add', '-A')
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-m', 'first')
    Set-Content -LiteralPath (Join-Path $origin "file.txt") -Value "two" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'second')

    Set-Content -LiteralPath $script:uvStub -Encoding utf8 -Value @'
Add-Content -LiteralPath $env:STUB_UV_LOG -Value ($args -join ' ') -Encoding utf8
if ([int]$env:STUB_UV_SLEEP -gt 0) { Start-Sleep -Seconds ([int]$env:STUB_UV_SLEEP) }
$code = [int]$env:STUB_UV_SYNC_EXIT
if ($code -ne 0) { Write-Output "stub uv failure $([guid]::NewGuid())" }
exit $code
'@
    $env:STUB_UV_LOG = $script:uvLog
    Reset-UvStub
    Set-Processes '[]'

    $null = & git clone --quiet $origin $work 2>&1
    if ($LASTEXITCODE -ne 0) { throw "clone failed" }
    New-Item -ItemType Directory -Path (Join-Path $work "deploy") -Force | Out-Null
    Copy-Item -LiteralPath $syncScript -Destination (Join-Path $work "deploy/sync-repo.ps1") -Force
    Copy-Item -LiteralPath (Join-Path $repoRoot "deploy/DaemonPython.ps1") -Destination (Join-Path $work "deploy/DaemonPython.ps1") -Force

    # A real venv whose editable .pth points at the fixture's src, so the readiness check and the
    # import check run for real (the venv is git-ignored, as on the host).
    . (Join-Path $repoRoot "deploy/DaemonPython.ps1")
    $basePython = (Get-Command python -ErrorAction SilentlyContinue)
    if (-not $basePython) { $basePython = Get-Command python3 -ErrorAction Stop }
    & $basePython.Source -m venv --without-pip (Join-Path $work ".venv")
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
    $layout = Get-DaemonLayout -CheckoutRoot $work -DataDir $script:dataDir
    Write-Utf8 (Join-Path $layout.SitePackages $DaemonEditablePthName) ($layout.Src + "`n")
    $venvPythonJson = ($layout.Python | ConvertTo-Json)

    Write-Host "sync-repo — the happy paths"
    $v = Get-SyncVerdict $work
    Check "already at origin/main -> current" 'current' $v.status
    Check "first run records the checked HEAD as the deploy SHA" (Invoke-Fixture-Git $work @('rev-parse', 'HEAD')) (Get-RecordedSha)
    Check "nothing changed -> no marker" $false (Test-Marker)

    $head = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'HEAD~1')
    $v = Get-SyncVerdict $work
    Check "one commit behind -> updated" 'updated' $v.status
    Check "updated reports 1 commit" 1 $v.commits
    Check "fast-forward actually moved HEAD" $head (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    Check "updated -> deploy SHA recorded (head == target)" $head (Get-RecordedSha)
    Check "updated -> marker removed on success" $false (Test-Marker)
    Check "no dependency manifests touched -> no uv sync" $false $v.synced_deps
    Check "no pyproject.toml / uv.lock at all -> uv never called" 0 (Get-UvCalls).Count

    Write-Host "sync-repo — refuses to touch anything it should not"
    Add-Content -LiteralPath (Join-Path $work "file.txt") -Value "local edit"
    $v = Get-SyncVerdict $work
    Check "modified tracked file -> blocked" 'blocked' $v.status
    $null = Invoke-Fixture-Git $work @('checkout', '--', 'file.txt')

    # The live host carries untracked notes (spec/loop-autonomy-control.md); they must never block.
    Set-Content -LiteralPath (Join-Path $work "untracked-note.md") -Value "scratch" -Encoding utf8
    $v = Get-SyncVerdict $work
    Check "untracked file does NOT block" 'current' $v.status
    Remove-Item -LiteralPath (Join-Path $work "untracked-note.md") -Force

    $null = Invoke-Fixture-Git $work @('commit', '--quiet', '--allow-empty', '-m', 'local only')
    $v = Get-SyncVerdict $work
    Check "diverged from origin -> blocked" 'blocked' $v.status
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'origin/main')

    $null = Invoke-Fixture-Git $work @('switch', '--quiet', '-c', 'feature/x')
    $v = Get-SyncVerdict $work
    Check "not on main -> skipped" 'skipped' $v.status
    Check "skipped names the branch" 'feature/x' $v.branch
    $null = Invoke-Fixture-Git $work @('switch', '--quiet', 'main')

    # Gate PR-b2 r1 #3: the branch guard is case-sensitive; 'Main' is not main.
    $null = Invoke-Fixture-Git $work @('branch', '-M', 'main', 'Main')
    $v = Get-SyncVerdict $work
    Check "branch named Main -> skipped" 'skipped' $v.status
    Check "Main skip names the branch" 'Main' $v.branch
    $null = Invoke-Fixture-Git $work @('branch', '-M', 'Main', 'main')

    # Gate PR-b2 r1 #4: a local tag named origin/main (ambiguity warnings off) is never the target.
    $headNow = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    $decoy = Invoke-Fixture-Git $work @('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'decoy')
    $null = Invoke-Fixture-Git $work @('config', 'core.warnAmbiguousRefs', 'false')
    $null = Invoke-Fixture-Git $work @('tag', 'origin/main', $decoy)
    $v = Get-SyncVerdict $work
    Check "tag named origin/main -> remote target, current" 'current' $v.status
    Check "tag named origin/main -> HEAD not moved to the tag" $headNow (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    $null = Invoke-Fixture-Git $work @('tag', '-d', 'origin/main')
    $null = Invoke-Fixture-Git $work @('config', '--unset', 'core.warnAmbiguousRefs')

    Write-Host "sync-repo — lock and live daemon Python (r14)"
    $held = New-Object System.Threading.Mutex($false, $script:mutexName)
    $null = $held.WaitOne()
    try { $v = Get-SyncVerdict $work } finally { $held.ReleaseMutex(); $held.Dispose() }
    Check "lock held elsewhere -> deferred" 'deferred' $v.status

    Add-OriginCommit 'file.txt' "three`n" 'third'
    $before = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    Set-Processes ("[{""Name"":""python.exe"",""ProcessId"":4242,""ExecutablePath"":$venvPythonJson,""CommandLine"":""x""}]")
    $v = Get-SyncVerdict $work
    Check "a live daemon python (exe under .venv) -> deferred" 'deferred' $v.status
    Check "deferred -> HEAD not moved" $before (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    Check "deferred -> no marker" $false (Test-Marker)
    Set-Processes ('[{"Name":"python.exe","ProcessId":4343,"ExecutablePath":"C:/other/python.exe","CommandLine":null}]')
    $v = Get-SyncVerdict $work
    Check "a python whose CommandLine is unreadable -> deferred" 'deferred' $v.status
    CheckTrue "deferred names the pid" ($v.reason.Contains('4343')) $v.reason
    Set-Content -LiteralPath $script:procList -Value 'THROW' -Encoding utf8
    $v = Get-SyncVerdict $work
    Check "process list unreadable -> deferred" 'deferred' $v.status
    Set-Processes ('[{"Name":"python.exe","ProcessId":4444,"ExecutablePath":"C:/other/python.exe","CommandLine":"python other.py"}]')
    $v = Get-SyncVerdict $work
    Check "an unrelated, readable python does not stop the update" 'updated' $v.status
    Set-Processes '[]'

    # --- venv sync on deps_hash ----------------------------------------------------------------
    Write-Host "sync-repo — venv sync keyed on deps_hash, --locked, checks, marker"
    $null = Invoke-Fixture-Git $work @('remote', 'set-url', 'origin', $origin)
    Set-Content -LiteralPath (Join-Path $origin "pyproject.toml") -Value "[project]`nname = 'x'" -Encoding utf8
    Set-Content -LiteralPath (Join-Path $origin "uv.lock") -Value "version = 1" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('add', '-A')
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-m', 'add manifests')

    Reset-UvStub
    $v = Get-SyncVerdict $work
    $expected = Get-ExpectedDepsHash $work
    Check "manifests arrive -> updated" 'updated' $v.status
    Check "manifests arrive -> synced_deps" $true $v.synced_deps
    $calls = Get-UvCalls
    Check "uv is called once (the import check runs the venv's python, not uv)" 1 $calls.Count
    Check "uv sync runs with --locked" 'sync --locked' $calls[0]
    Check "recorded hash is the hash computed before the sync" $expected (Get-RecordedHash)

    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "hash matches the record -> current" 'current' $v.status
    Check "hash matches the record -> no sync" $false $v.synced_deps
    Check "hash matches the record -> uv not called" 0 (Get-UvCalls).Count

    Add-Content -LiteralPath (Join-Path $origin "pyproject.toml") -Value "version = '2'" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'pyproject only')
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "pyproject.toml-only change -> synced" $true $v.synced_deps
    Check "pyproject.toml-only change -> uv sync --locked ran" 'sync --locked' (Get-UvCalls)[0]
    Check "pyproject.toml-only change -> new hash recorded" (Get-ExpectedDepsHash $work) (Get-RecordedHash)

    # A lock that does not match: uv sync --locked fails. Nothing recorded, the marker stays, and
    # the next run stops instead of retrying (a partly updated venv must not run — B34).
    Add-Content -LiteralPath (Join-Path $origin "pyproject.toml") -Value "dependencies = ['y']" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'stale lock')
    $hashBefore = Get-RecordedHash
    $shaBefore = Get-RecordedSha
    Reset-UvStub -SyncExit 2
    $v1 = Get-SyncVerdict $work
    Check "lock mismatch -> failed" 'failed' $v1.status
    Check "lock mismatch -> deps_hash reported" (Get-ExpectedDepsHash $work) $v1.deps_hash
    Check "lock mismatch -> record untouched" $hashBefore (Get-RecordedHash)
    Check "lock mismatch -> deploy SHA untouched" $shaBefore (Get-RecordedSha)
    Check "lock mismatch -> marker kept" $true (Test-Marker)
    Check "lock mismatch -> no import check after a failed sync" 1 (Get-UvCalls).Count
    CheckTrue "lock mismatch after a pull -> reason says pulled, and names --locked" `
        ($v1.reason.StartsWith('pulled, but') -and $v1.reason.Contains('--locked')) $v1.reason
    Check "lock mismatch -> the tracked uv.lock was not rewritten (worktree clean)" '' `
        (Invoke-Fixture-Git $work @('status', '--porcelain', '--untracked-files=no'))
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "marker present -> next run deferred" 'deferred' $v.status
    Check "marker present -> update_marker_present" $true $v.update_marker_present
    Check "marker present -> uv not called" 0 (Get-UvCalls).Count
    # The same failure again (the marker removed by hand only to get a second verdict): same key.
    Remove-Item -LiteralPath $markerPath -Force
    Reset-UvStub -SyncExit 2
    $v2 = Get-SyncVerdict $work
    Check "same state -> same deps_hash (stable dedup key)" $v1.deps_hash $v2.deps_hash
    CheckTrue "uv's text differed between the two failures (the key does not depend on it)" ($v1.reason -ne $v2.reason)

    Write-Host "sync-repo -ClearUpdateMarker (r13/r14)"
    $clear = @('-ClearUpdateMarker')
    Reset-UvStub -SyncExit 2
    $v = Get-SyncVerdict $work $clear
    Check "clear: uv sync fails (import would pass) -> refused (B37)" 'refused' $v.status
    Check "clear: refused exits non-zero" 1 $v.exit_code
    Check "clear: refused keeps the marker" $true (Test-Marker)
    Check "clear: refused keeps deps_hash" $hashBefore (Get-RecordedHash)
    Set-Processes ("[{""Name"":""python.exe"",""ProcessId"":4242,""ExecutablePath"":$venvPythonJson,""CommandLine"":""x""}]")
    Reset-UvStub
    $v = Get-SyncVerdict $work $clear
    Check "clear: a live daemon python -> refused" 'refused' $v.status
    Check "clear: live daemon -> uv not called" 0 (Get-UvCalls).Count
    Set-Processes '[]'
    $sawUv = Invoke-KilledMidSync $clear
    CheckTrue "clear: killed fixture reached uv sync" $sawUv
    Check "clear: parent killed mid uv sync -> marker kept" $true (Test-Marker)
    $v = Get-SyncVerdict $work
    Check "clear: after the killed clear, a normal run is deferred" 'deferred' $v.status
    $mut = New-Object System.Threading.Mutex($false, $script:mutexName)
    $layoutForStart = $layout
    $s = Start-DaemonPython -Layout $layoutForStart -Arguments @('-c', 'pass') -MutexName $script:mutexName -LockTimeoutMs 2000 -Lister { @() }
    Check "clear: after the killed clear, Start-DaemonPython refuses (update-marker-present)" 'update-marker-present' $s.Status
    $mut.Dispose()
    # Fix the lock in origin, then catch up by hand (recovery step 2) and clear.
    Set-Content -LiteralPath (Join-Path $origin "uv.lock") -Value "version = 2" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'lock fixed')
    $null = Invoke-Fixture-Git $work @('fetch', '--quiet', 'origin')
    $null = Invoke-Fixture-Git $work @('merge', '--quiet', '--ff-only', 'origin/main')
    Reset-UvStub
    $v = Get-SyncVerdict $work $clear
    Check "clear: HEAD == origin/main, all checks pass -> cleared" 'cleared' $v.status
    Check "clear: cleared exits 0" 0 $v.exit_code
    Check "clear: marker removed" $false (Test-Marker)
    Check "clear: deps_hash recorded" (Get-ExpectedDepsHash $work) (Get-RecordedHash)
    Check "clear: deploy SHA recorded (HEAD == origin/main)" (Invoke-Fixture-Git $work @('rev-parse', 'HEAD')) (Get-RecordedSha)
    Reset-UvStub
    $v = Get-SyncVerdict $work $clear
    Check "clear again with no marker -> refused (B39)" 'refused' $v.status
    Check "clear again -> exits non-zero" 1 $v.exit_code
    Check "clear again -> uv not called" 0 (Get-UvCalls).Count
    CheckTrue "clear again -> says nothing to clear" ($v.reason.Contains('nothing to clear')) $v.reason

    Write-Utf8 $markerPath '{not json'
    Reset-UvStub
    $v = Get-SyncVerdict $work $clear
    Check "clear: corrupt marker -> refused" 'refused' $v.status
    Check "clear: corrupt marker kept" $true (Test-Marker)
    Check "clear: corrupt marker -> uv not called" 0 (Get-UvCalls).Count
    Remove-Item -LiteralPath $markerPath -Force

    # B33/B36: stopped before the ff. HEAD = recorded A, origin/main = B. Clear keeps A recorded.
    $shaA = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    Add-OriginCommit 'file.txt' "four`n" 'fourth'
    $null = Invoke-Fixture-Git $work @('fetch', '--quiet', 'origin')
    Set-DaemonUpdateMarker -Layout $layout -Target (Invoke-Fixture-Git $work @('rev-parse', 'origin/main')) -Phase 'ff'
    $v = Get-SyncVerdict $work $clear
    Check "clear: HEAD = recorded A, origin/main = B -> cleared" 'cleared' $v.status
    Check "clear: A stays recorded" $shaA (Get-RecordedSha)
    $v = Get-SyncVerdict $work
    Check "clear at A, next normal run fast-forwards to B" 'updated' $v.status
    # HEAD = C, neither recorded nor origin/main -> refused.
    $null = Invoke-Fixture-Git $work @('commit', '--quiet', '--allow-empty', '-m', 'local C')
    Set-DaemonUpdateMarker -Layout $layout -Target 'x' -Phase 'ff'
    $v = Get-SyncVerdict $work $clear
    Check "clear: HEAD neither recorded nor origin/main -> refused" 'refused' $v.status
    Check "clear: refused keeps the marker" $true (Test-Marker)
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'origin/main')
    $v = Get-SyncVerdict $work $clear
    Check "clear: back at origin/main -> cleared" 'cleared' $v.status

    Write-Host "sync-repo — a normal update killed mid uv sync keeps the marker"
    Add-Content -LiteralPath (Join-Path $origin "uv.lock") -Value "# bump" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'lock bump')
    $sawUv = Invoke-KilledMidSync
    CheckTrue "normal: killed fixture reached uv sync" $sawUv
    Check "normal: parent killed mid uv sync -> marker kept" $true (Test-Marker)
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "normal: next run deferred, uv not called" 'deferred|0' ("$($v.status)|$((Get-UvCalls).Count)")
    $v = Get-SyncVerdict $work $clear
    Check "normal: recovered with -ClearUpdateMarker" 'cleared' $v.status

    Write-Host "sync-repo - the marker is cleared only once the deploy SHA is recorded (gate r1 #2, PR-b)"
    # A directory where deployed-sha.json belongs makes the atomic record write throw. The ff to the
    # captured target still happens, but the run must fail, keep the marker, and not report success.
    Remove-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'origin/main')
    $tgt = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'HEAD~1')
    Remove-Item -LiteralPath $deployedPath -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $deployedPath -Force | Out-Null
    $v = Get-SyncVerdict $work
    Check "record fails -> failed, not updated" 'failed' $v.status
    CheckTrue "record fails -> reason names the record" ("$($v.reason)" -match 'could not record')
    Check "record fails -> the update marker is kept" $true (Test-Marker)
    Check "record fails -> HEAD is the captured target (ff to the SHA, not a moving ref)" $tgt (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    Remove-Item -LiteralPath $deployedPath -Recurse -Force
    Remove-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
    $v = Get-SyncVerdict $work
    Check "record writable again -> current" 'current' $v.status
    Check "record writable again -> the deploy SHA is recorded" $tgt (Get-RecordedSha)
    CheckTrue "current -> pycache size reported (read-only, Obj-1-8)" ($null -ne $v.pycache_bytes -or $null -ne $v.pycache_notice)

    Write-Host "sync-repo -ClearUpdateMarker - a record write that fails refuses and keeps the marker (gate PR-b r1 #6/#7)"
    # HEAD == origin/main, the old record differs, and the deploy record cannot be written: recovery
    # must not clear the marker, and must still answer with structured JSON.
    Remove-Item -LiteralPath $deployedPath -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $deployedPath -Force | Out-Null
    Set-DaemonUpdateMarker -Layout $layout -Target $tgt -Phase 'ff'
    Reset-UvStub
    $v = Get-SyncVerdict $work @('-ClearUpdateMarker')
    Check "clear: deploy record unwritable -> refused (JSON verdict)" 'refused' $v.status
    Check "clear: deploy record unwritable -> exits non-zero" 1 $v.exit_code
    Check "clear: deploy record unwritable -> marker kept" $true (Test-Marker)
    Remove-Item -LiteralPath $deployedPath -Recurse -Force
    # The deps record unwritable during recovery: same contract.
    $vsBackup = if (Test-Path -LiteralPath $script:venvStatePath) { Get-Content -LiteralPath $script:venvStatePath -Raw } else { $null }
    Remove-Item -LiteralPath $script:venvStatePath -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $script:venvStatePath -Force | Out-Null
    Reset-UvStub
    $v = Get-SyncVerdict $work @('-ClearUpdateMarker')
    Check "clear: deps record unwritable -> refused (JSON verdict)" 'refused' $v.status
    Check "clear: deps record unwritable -> marker kept" $true (Test-Marker)
    Remove-Item -LiteralPath $script:venvStatePath -Recurse -Force
    if ($null -ne $vsBackup) { Write-Utf8 $script:venvStatePath $vsBackup }
    Reset-UvStub
    $v = Get-SyncVerdict $work @('-ClearUpdateMarker')
    Check "clear: records writable again -> cleared" 'cleared' $v.status
    Check "clear: records writable again -> deploy SHA recorded" $tgt (Get-RecordedSha)
    Write-Host "sync-repo — an import failure after the pull keeps the marker"
    Add-OriginCommit 'src/spirrow_mindwire/loop_runner.py' "raise ImportError('broken')`n" 'broken module'
    $v = Get-SyncVerdict $work
    Check "broken module -> failed" 'failed' $v.status
    CheckTrue "broken module -> reason names the import" ($v.reason.Contains('do not import')) $v.reason
    Check "broken module -> marker kept" $true (Test-Marker)
    $v = Get-SyncVerdict $work $clear
    Check "broken module at HEAD -> clear refused" 'refused' $v.status

    Write-Host "wrapper — Get-DeployHealthSignature keys venv-sync failures on deps_hash"
    $wrapper = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
    $wAst = [System.Management.Automation.Language.Parser]::ParseFile($wrapper, [ref]$null, [ref]$null)
    $fn = $wAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-DeployHealthSignature' }, $true) | Select-Object -First 1
    if (-not $fn) { throw "Get-DeployHealthSignature not found in the wrapper" }
    Invoke-Expression $fn.Extent.Text
    $fnM = $wAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Test-DeployVerdictHasMarker' }, $true) | Select-Object -First 1
    if (-not $fnM) { throw "Test-DeployVerdictHasMarker not found in the wrapper" }
    Invoke-Expression $fnM.Extent.Text
    $m1 = [pscustomobject]@{ status = 'deferred'; update_marker_present = $true; reason = 'a' }
    $m2 = [pscustomobject]@{ status = 'deferred'; update_marker_present = $true; reason = 'b' }
    Check "marker deferred -> one stable signature" 'deferred:update_marker_present' (Get-DeployHealthSignature -Sync $m1)
    Check "marker deferred, other reason text -> same signature" (Get-DeployHealthSignature -Sync $m1) (Get-DeployHealthSignature -Sync $m2)
    Check "transient deferred (no marker) is not a marker verdict" $false (Test-DeployVerdictHasMarker -Sync ([pscustomobject]@{ status = 'deferred'; reason = 'pids 1' }))
    Check "same deps_hash, different uv text -> same signature" `
        (Get-DeployHealthSignature -Sync $v1) (Get-DeployHealthSignature -Sync $v2)
    Check "deps signature shape" "failed:deps:$($v1.deps_hash)" (Get-DeployHealthSignature -Sync $v1)
    $other = [pscustomobject]@{ status = 'failed'; deps_hash = 'abc'; reason = 'x' }
    CheckTrue "different deps_hash -> different signature (a new commit re-alerts)" `
        ((Get-DeployHealthSignature -Sync $other) -ne (Get-DeployHealthSignature -Sync $v1))
    $gitFail = [pscustomobject]@{ status = 'failed'; reason = 'fetch failed: x' }
    Check "git-step failure keeps the status:reason key" 'failed:fetch failed: x' (Get-DeployHealthSignature -Sync $gitFail)

    Write-Host "sync-repo — an unreachable origin is reported, not thrown"
    # The previous case left its marker on purpose; this case is about the fetch, not the marker.
    Remove-Item -LiteralPath $markerPath -Force -ErrorAction SilentlyContinue
    $null = Invoke-Fixture-Git $work @('remote', 'set-url', 'origin', (Join-Path $root "does-not-exist"))
    $v = Get-SyncVerdict $work
    Check "unreachable origin -> failed" 'failed' $v.status
    Check "failure reason is a single line" $true (-not $v.reason.Contains("`n"))
}
finally {
    if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
}

Write-Host ""
if ($script:failures -gt 0) { Write-Host "sync-repo: $($script:failures) check(s) FAILED"; exit 1 }
Write-Host "sync-repo: all checks passed"
exit 0
