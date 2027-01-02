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

# Runs the script under test inside $work and returns its parsed JSON verdict.
# -StatePath, -DataDir, -Uv, -MutexName and -ProcessListPath are always passed: every record lands
# in the fixture, never in the host's data root; uv is a stub; the lock is the test's own; and the
# process list is the fixture's, so this host's real Python processes never decide a check.
function Get-SyncVerdict {
    param([string]$WorkDir)
    $raw = & pwsh -NoProfile -File (Join-Path $WorkDir "deploy/sync-repo.ps1") `
        -StatePath $script:venvStatePath -Uv $script:uvStub -DataDir $script:dataDir `
        -MutexName $script:mutexName -ProcessListPath $script:procList -LockTimeoutMs 2000 2>&1
    $json = $raw | ForEach-Object { "$_" } | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1
    if (-not $json) { throw "sync-repo.ps1 produced no JSON. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')" }
    return ($json | ConvertFrom-Json)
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
function Reset-UvStub {
    param([int]$SyncExit = 0)
    $env:STUB_UV_SYNC_EXIT = "$SyncExit"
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
try {
    New-Item -ItemType Directory -Path $origin -Force | Out-Null
    $null = Invoke-Fixture-Git $origin @('init', '--quiet', '-b', 'main')
    Write-Utf8 (Join-Path $origin ".gitignore") ".venv/`n__pycache__/`n"
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/__init__.py") ""
    # Gate #791 r1 #4: importing loop_runner appends a line to $env:FIXTURE_IMPORT_LOG (when set), so a
    # test can see whether the import check ran.
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/loop_runner.py") "import os`n_p = os.environ.get('FIXTURE_IMPORT_LOG')`nif _p:`n    open(_p, 'a').write('loop_runner\n')`nOK = 1`n"
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/decision_request/__init__.py") ""
    Write-Utf8 (Join-Path $origin "src/spirrow_mindwire/decision_request/cli.py") "OK = 1`n"
    Set-Content -LiteralPath (Join-Path $origin "file.txt") -Value "one" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('add', '-A')
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-m', 'first')
    Set-Content -LiteralPath (Join-Path $origin "file.txt") -Value "two" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'second')

    Set-Content -LiteralPath $script:uvStub -Encoding utf8 -Value @'
Add-Content -LiteralPath $env:STUB_UV_LOG -Value ($args -join ' ') -Encoding utf8
# Gate #791 r2 #3: when STUB_UV_RECORD_AT_ENTRY is set, copy the deploy record as uv starts.
if ($env:STUB_UV_RECORD_AT_ENTRY) {
    $src = $env:STUB_UV_DEPLOYED_PATH
    $txt = if (Test-Path -LiteralPath $src -PathType Leaf) { Get-Content -LiteralPath $src -Raw } else { '<missing>' }
    Set-Content -LiteralPath $env:STUB_UV_RECORD_AT_ENTRY -Value $txt -Encoding utf8
}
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
    Check "updated -> no marker written (PR-b2w has none)" $false (Test-Marker)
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
    Write-Host "sync-repo — venv sync keyed on deps_hash, --locked, checks"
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
    $importLog = Join-Path $root 'import-evidence.log'
    $env:FIXTURE_IMPORT_LOG = $importLog
    $v = Get-SyncVerdict $work
    $env:FIXTURE_IMPORT_LOG = $null
    Check "pyproject.toml-only change -> the import check ran (import evidence written)" $true (Test-Path -LiteralPath $importLog)
    Check "pyproject.toml-only change -> synced" $true $v.synced_deps
    Check "pyproject.toml-only change -> uv sync --locked ran" 'sync --locked' (Get-UvCalls)[0]
    Check "pyproject.toml-only change -> new hash recorded" (Get-ExpectedDepsHash $work) (Get-RecordedHash)

    # A lock that does not match: uv sync --locked fails. Nothing recorded (deps hash, deploy SHA).
    Add-Content -LiteralPath (Join-Path $origin "pyproject.toml") -Value "dependencies = ['y']" -Encoding utf8
    $null = Invoke-Fixture-Git $origin @('commit', '--quiet', '-a', '-m', 'stale lock')
    $hashBefore = Get-RecordedHash
    $shaBefore = Get-RecordedSha
    Reset-UvStub -SyncExit 2
    if (Test-Path -LiteralPath $importLog) { Remove-Item -LiteralPath $importLog -Force }
    $env:FIXTURE_IMPORT_LOG = $importLog
    $v1 = Get-SyncVerdict $work
    $env:FIXTURE_IMPORT_LOG = $null
    Check "lock mismatch -> failed" 'failed' $v1.status
    Check "lock mismatch -> deps_hash reported" (Get-ExpectedDepsHash $work) $v1.deps_hash
    Check "lock mismatch -> record untouched" $hashBefore (Get-RecordedHash)
    Check "lock mismatch -> deploy SHA untouched" $shaBefore (Get-RecordedSha)
    Check "lock mismatch -> no marker written" $false (Test-Marker)
    Check "lock mismatch -> only the failed uv sync ran" 1 (Get-UvCalls).Count
    Check "lock mismatch -> no import check after a failed sync (no import evidence)" $false (Test-Path -LiteralPath $importLog)
    CheckTrue "lock mismatch after a pull -> reason says pulled, and names --locked" `
        ($v1.reason.StartsWith('pulled, but') -and $v1.reason.Contains('--locked')) $v1.reason
    Check "lock mismatch -> the tracked uv.lock was not rewritten (worktree clean)" '' `
        (Invoke-Fixture-Git $work @('status', '--porcelain', '--untracked-files=no'))
    # The same failure again: same key.
    Reset-UvStub -SyncExit 2
    $v2 = Get-SyncVerdict $work
    Check "same state -> same deps_hash (stable dedup key)" $v1.deps_hash $v2.deps_hash
    CheckTrue "uv's text differed between the two failures (the key does not depend on it)" ($v1.reason -ne $v2.reason)

    Write-Host "sync-repo - a failed A->B update is re-synced and recorded on the same HEAD (Bohr r11)"
    # HEAD is already B (the target) and the record still says A. A run whose uv sync fails again
    # leaves A; a run whose uv sync succeeds records B. uv sync runs even when the deps hash is
    # unchanged, because the record differs.
    Check "after the failed update -> HEAD is the target" (Invoke-Fixture-Git $work @('rev-parse', 'origin/main')) (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    Check "after the failed update -> the record still says A" $shaBefore (Get-RecordedSha)
    Write-Utf8 $script:venvStatePath (@{ deps_hash = (Get-ExpectedDepsHash $work) } | ConvertTo-Json -Compress)
    Reset-UvStub -SyncExit 2
    $v = Get-SyncVerdict $work
    Check "r11: same HEAD, record A, deps hash matching, re-sync fails -> failed" 'failed' $v.status
    Check "r11: re-sync ran although the deps hash matched" 'sync --locked' (Get-UvCalls)[0]
    Check "r11: failed re-sync -> the record stays A" $shaBefore (Get-RecordedSha)
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "r11: re-sync succeeds -> current" 'current' $v.status
    Check "r11: re-sync succeeds -> the record is B" (Invoke-Fixture-Git $work @('rev-parse', 'HEAD')) (Get-RecordedSha)
    Check "r11: re-sync succeeds -> recorded_sha" $true $v.recorded_sha
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "r11: record matches afterwards -> current, uv not called" 'current|0' ("$($v.status)|$((Get-UvCalls).Count)")

    Write-Host "sync-repo - a same-HEAD sync withdraws the matching record first (gate #791 r1 #1)"
    # HEAD and the record both B, venv-sync.json missing: uv sync runs. If it fails, B must no longer
    # be authorized; a later passing run records B again.
    $headB = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    Remove-Item -LiteralPath $script:venvStatePath -Force
    Reset-UvStub -SyncExit 2
    $entryCopy = Join-Path $root "deployed-at-uv-entry.json"
    if (Test-Path -LiteralPath $entryCopy) { Remove-Item -LiteralPath $entryCopy -Force }
    $env:STUB_UV_RECORD_AT_ENTRY = $entryCopy
    $env:STUB_UV_DEPLOYED_PATH = $deployedPath
    try { $v = Get-SyncVerdict $work }
    finally { Remove-Item Env:STUB_UV_RECORD_AT_ENTRY, Env:STUB_UV_DEPLOYED_PATH -ErrorAction SilentlyContinue }
    # Gate #791 r2 #3: observed as uv starts, not after it returns.
    CheckTrue "same-HEAD failed sync -> uv saw the deploy record" (Test-Path -LiteralPath $entryCopy)
    $atEntry = (Get-Content -LiteralPath $entryCopy -Raw | ConvertFrom-Json)
    Check "same-HEAD failed sync -> record already withdrawn when uv started" $null $atEntry.deployed_sha
    Check "same-HEAD failed sync -> withdrawal names B" $headB $atEntry.withdrawn_sha
    Check "same-HEAD failed sync -> failed" 'failed' $v.status
    Check "same-HEAD failed sync -> uv sync --locked ran" 'sync --locked' (Get-UvCalls)[0]
    Check "same-HEAD failed sync -> record withdrawn" $null (Get-RecordedSha)
    Check "same-HEAD failed sync -> deps_hash reported" (Get-ExpectedDepsHash $work) $v.deps_hash
    $layoutT = Get-DaemonLayout -CheckoutRoot $work -DataDir $script:dataDir
    Check "same-HEAD failed sync -> Get-DeployedSha gives nothing (launch refused)" $null (Get-DeployedSha -Layout $layoutT)
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "same-HEAD sync passes -> current" 'current' $v.status
    Check "same-HEAD sync passes -> record is B again" $headB (Get-RecordedSha)

    Write-Host "sync-repo - a withdrawal that cannot be written skips uv and says the record may stand (gate #791 r2 #2)"
    # HEAD and record both B again, deps record missing: the withdrawal is due, and a directory at
    # its temp path makes the atomic write fail while the existing record stays readable.
    Remove-Item -LiteralPath $script:venvStatePath -Force
    $blockTmp = "$deployedPath.tmp"
    New-Item -ItemType Directory -Path $blockTmp -Force | Out-Null
    Reset-UvStub
    try { $v = Get-SyncVerdict $work }
    finally { Remove-Item -LiteralPath $blockTmp -Recurse -Force }
    Check "withdrawal fails -> failed" 'failed' $v.status
    Check "withdrawal fails -> uv not called" 0 (Get-UvCalls).Count
    Check "withdrawal fails -> the record still names B" $headB (Get-RecordedSha)
    CheckTrue "withdrawal fails -> reason says the record may still authorize" ("$($v.reason)" -like '*may still authorize launches*') "$($v.reason)"
    CheckTrue "withdrawal fails -> reason does not claim the SHA is unrecorded" (-not ("$($v.reason)" -like '*the deploy SHA is not recorded*')) "$($v.reason)"
    Check "withdrawal fails -> deps_hash reported" (Get-ExpectedDepsHash $work) $v.deps_hash
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "withdrawal writable again -> current" 'current' $v.status
    Check "withdrawal writable again -> record is B" $headB (Get-RecordedSha)

    Write-Host "sync-repo - a deps record that cannot be written fails and records no new SHA (gate #791 r1 #2/#3)"
    # The record names the previous commit A, so the pending ff to B is a new deployment (no withdrawal).
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'HEAD~1')
    $shaKept = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    Write-Utf8 $deployedPath (@{ deployed_sha = $shaKept } | ConvertTo-Json -Compress)
    Remove-Item -LiteralPath $script:venvStatePath -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $script:venvStatePath -Force | Out-Null
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "deps record fails -> failed" 'failed' $v.status
    CheckTrue "deps record fails -> reason names the deps hash" ("$($v.reason)" -match 'could not record the deps hash') $v.reason
    Check "deps record fails -> deps_hash reported (dedup key)" (Get-ExpectedDepsHash $work) $v.deps_hash
    Check "deps record fails -> deploy SHA unchanged" $shaKept (Get-RecordedSha)
    Remove-Item -LiteralPath $script:venvStatePath -Recurse -Force
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "deps record writable again -> current" 'current' $v.status
    Check "deps record writable again -> deploy SHA is HEAD" (Invoke-Fixture-Git $work @('rev-parse', 'HEAD')) (Get-RecordedSha)

    Write-Host "sync-repo - success is reported only once the deploy SHA is recorded (gate r1 #2, PR-b)"
    # A directory where deployed-sha.json belongs makes the atomic record write throw. The ff to the
    # captured target still happens, but the run must fail and not report success.
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'origin/main')
    $tgt = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'HEAD~1')
    Remove-Item -LiteralPath $deployedPath -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $deployedPath -Force | Out-Null
    $v = Get-SyncVerdict $work
    Check "record fails -> failed, not updated" 'failed' $v.status
    CheckTrue "record fails -> reason names the record" ("$($v.reason)" -match 'could not record')
    Check "record fails -> deps_hash reported (gate #791 r1 #2)" (Get-ExpectedDepsHash $work) $v.deps_hash
    Check "record fails -> HEAD is the captured target (ff to the SHA, not a moving ref)" $tgt (Invoke-Fixture-Git $work @('rev-parse', 'HEAD'))
    Remove-Item -LiteralPath $deployedPath -Recurse -Force
    $v = Get-SyncVerdict $work
    Check "record writable again -> current" 'current' $v.status
    Check "record writable again -> the deploy SHA is recorded" $tgt (Get-RecordedSha)
    CheckTrue "current -> pycache size reported (read-only, Obj-1-8)" ($null -ne $v.pycache_bytes -or $null -ne $v.pycache_notice)

    Write-Host "sync-repo — an import failure after the pull does not record the SHA"
    Add-OriginCommit 'src/spirrow_mindwire/loop_runner.py' "raise ImportError('broken')`n" 'broken module'
    $v = Get-SyncVerdict $work
    Check "broken module -> failed" 'failed' $v.status
    CheckTrue "broken module -> reason names the import" ($v.reason.Contains('do not import')) $v.reason
    Check "broken module -> the deploy SHA is not the broken HEAD" $true ((Get-RecordedSha) -cne (Invoke-Fixture-Git $work @('rev-parse', 'HEAD')))

    Write-Host "sync-repo - checks failing on an already authorized HEAD do not claim it is unrecorded (gate #791 r3 #1)"
    # The record names the broken HEAD C and the deps record (from the last passing run; the broken
    # commit changes no manifest) matches, so the ff back to C runs no
    # uv and no withdrawal; the import check fails and the record still names C.
    $headC = Invoke-Fixture-Git $work @('rev-parse', 'HEAD')
    Write-Utf8 $deployedPath (@{ deployed_sha = $headC } | ConvertTo-Json -Compress)
    $null = Invoke-Fixture-Git $work @('reset', '--quiet', '--hard', 'HEAD~1')
    Reset-UvStub
    $v = Get-SyncVerdict $work
    Check "authorized HEAD, checks fail -> failed" 'failed' $v.status
    Check "authorized HEAD, checks fail -> uv not called" 0 (Get-UvCalls).Count
    Check "authorized HEAD, checks fail -> the record still names C" $headC (Get-RecordedSha)
    CheckTrue "authorized HEAD, checks fail -> reason says the record may stand" ("$($v.reason)" -like '*may still authorize launches*') "$($v.reason)"
    CheckTrue "authorized HEAD, checks fail -> reason does not claim the SHA is unrecorded" (-not ("$($v.reason)" -like '*the deploy SHA is not recorded*')) "$($v.reason)"

    Write-Host "wrapper — Get-DeployHealthSignature keys venv-sync failures on deps_hash"
    $wrapper = Join-Path $repoRoot "deploy/run-conductor-scheduled.ps1"
    $wAst = [System.Management.Automation.Language.Parser]::ParseFile($wrapper, [ref]$null, [ref]$null)
    $fn = $wAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-DeployHealthSignature' }, $true) | Select-Object -First 1
    if (-not $fn) { throw "Get-DeployHealthSignature not found in the wrapper" }
    Invoke-Expression $fn.Extent.Text
    Check "same deps_hash, different uv text -> same signature" `
        (Get-DeployHealthSignature -Sync $v1) (Get-DeployHealthSignature -Sync $v2)
    Check "deps signature shape" "failed:deps:$($v1.deps_hash)" (Get-DeployHealthSignature -Sync $v1)
    $other = [pscustomobject]@{ status = 'failed'; deps_hash = 'abc'; reason = 'x' }
    CheckTrue "different deps_hash -> different signature (a new commit re-alerts)" `
        ((Get-DeployHealthSignature -Sync $other) -ne (Get-DeployHealthSignature -Sync $v1))
    $gitFail = [pscustomobject]@{ status = 'failed'; reason = 'fetch failed: x' }
    Check "git-step failure keeps the status:reason key" 'failed:fetch failed: x' (Get-DeployHealthSignature -Sync $gitFail)

    Write-Host "sync-repo — an unreachable origin is reported, not thrown"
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
