"""T-unified-stop-watchdog PR-2: the wrapper's stop notices that the stall-ledger takes over.

Rule (Takahito, 2026-12-01): a wrapper notice may be left to the stall-ledger only if (a) the
parallel run caught the stop on both channels, or (b) a reproduction test shows the stall-ledger
catches it. The parallel run (2026-11-30 07:43Z .. 2026-12-02 00:45Z, T-unified-stop-watchdog
msg-10538) gave (a) for the quarantine notice and its escalated/stale transition. This file is (b)
for the dirty shared clone, on all three wrapper paths that notify it (the per-candidate exit 8,
the per-tick re-judge that finds it still dirty, and the re-judge that cannot run): each leaves the
repo in ``state/dirty-clones.json``, and the stall-ledger's standing stop reads that file.

The state file is written by the wrapper's own functions, lifted out of the sweep script's AST and
run in pwsh (dot-sourcing would run the sweep), so a change to what the wrapper writes is seen
here. pwsh is a hard requirement of the repository gate (``.mindwire-gate``).

It also pins the switch itself (``Send-StopNotificationIfChanged``) and the exact set of notices
routed through it, so a notice can only be moved over with its evidence written down here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spirrow_mindwire.stall_ledger import standing
from spirrow_mindwire.stall_ledger.notify import NoticeState, OpenStop, plan
from spirrow_mindwire.stall_ledger.reasons import load_state_files

REPO_ROOT = Path(__file__).resolve().parent.parent
SWEEP = REPO_ROOT / "deploy" / "run-conductor-scheduled.ps1"

_LIFT = r"""
$ErrorActionPreference = 'Stop'
$errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $env:MW_T_REPO 'deploy/run-conductor-scheduled.ps1'), [ref]$null, [ref]$errs)
if ($errs) { throw 'sweep script does not parse' }
$script:logLines = @()
function Write-Log { param([string]$Message) $script:logLines += $Message }
$script:sent = @()
function Send-Notification {
    param([string]$Message) $script:sent += $Message; return @{ status = 'sent' }
}
$fns = $ast.FindAll(
    { param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($name in @(__NAMES__)) {
    $fn = $fns | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    if (-not $fn) { throw "function not found in sweep script: $name" }
    Invoke-Expression $fn.Extent.Text
}
"""


def _pwsh() -> str:
    exe = shutil.which("pwsh")
    assert exe, "pwsh is required by the repository gate (.mindwire-gate) and by these tests"
    return exe


def _run(names: list[str], body: str, **env_extra: str) -> str:
    script = _LIFT.replace("__NAMES__", ", ".join(f"'{n}'" for n in names)) + body
    env = {k: v for k, v in os.environ.items() if k != "MINDWIRE_STALL_NOTIFY"}
    env.update(MW_T_REPO=str(REPO_ROOT), **env_extra)
    proc = subprocess.run(
        [_pwsh(), "-NoProfile", "-NonInteractive", "-Command", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"pwsh failed:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout


# ── (b) the dirty shared clone ──────────────────────────────────────────────────────────

_PARK = r"""
. (Join-Path $env:MW_T_REPO 'deploy/lib/Lease.ps1')  # the sweep's Get-JsonState
$parked = ConvertTo-DirtyCloneParking -State (Get-JsonState -Path $env:MW_T_FILE)
$payload = @{
    reason = $env:MW_T_REASON; head = 'feature/x'; detail = ''; porcelain = @(' M src/a.py')
} | ConvertTo-Json -Compress
$notice = Get-DirtyCloneNotice -RepoDir $env:MW_T_CLONE -CandidateKey 'p/T-a' `
    -Output @("MINDWIRE_DIRTY_CLONE_PAYLOAD $payload") -ExitCode 8
Set-DirtyCloneParked -Parked $parked -RepoDir $env:MW_T_CLONE -Notice $notice -NowIso $env:MW_T_NOW
Save-JsonState -Path $env:MW_T_FILE -State $parked
"""

_PARK_FUNCS = [
    "Save-JsonState",
    "ConvertTo-DirtyCloneRepoKey",
    "ConvertTo-DirtyCloneParking",
    "Get-DirtyCloneNotice",
    "Set-DirtyCloneParked",
]

T0 = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)


def _park(state_dir: Path, clone: Path, *, reason: str, now: datetime) -> None:
    _run(
        _PARK_FUNCS,
        _PARK,
        MW_T_FILE=str(state_dir / "dirty-clones.json"),
        MW_T_CLONE=str(clone),
        MW_T_REASON=reason,
        MW_T_NOW=now.isoformat(),
    )


def _remember(state: NoticeState, stops: list[OpenStop], now: datetime) -> None:
    for s in stops:
        state.records[s.notice_id] = {
            "unit": s.unit,
            "since": s.since.isoformat(),
            "last_sent_at": now.isoformat(),
        }


def test_a_clone_the_wrapper_parks_is_notified_on_the_next_ledger_tick(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clone = tmp_path / "impl"
    clone.mkdir()
    _park(state_dir, clone, reason="dirty_tree", now=T0)

    stops = standing.clone_stops(load_state_files(state_dir), now=T0 + timedelta(minutes=15))
    (stop,) = stops
    assert stop.since == T0
    assert stop.causes == ("clone_dirty",)
    assert "未 commit の変更がある (`dirty_tree`)" in stop.reason
    assert str(clone) in stop.reason

    got = plan(stops, state=NoticeState(), failing_sources={}, now=T0 + timedelta(minutes=15))
    (message,) = got.messages
    assert got.first == stops
    assert "未 commit の変更がある" in message.text
    assert f"`git -C {clone} status`" in message.text


def test_a_clone_still_dirty_on_the_re_judge_is_one_stop_not_a_new_one(tmp_path: Path) -> None:
    """The per-tick re-judge re-parks with the same ``since``; the probe-failed path leaves the
    row as it is. Either way the stall-ledger sees one open stop and says nothing new."""
    state_dir = tmp_path / "state"
    clone = tmp_path / "impl"
    clone.mkdir()
    _park(state_dir, clone, reason="dirty_tree", now=T0)
    first = standing.clone_stops(load_state_files(state_dir), now=T0 + timedelta(minutes=15))
    state = NoticeState()
    _remember(state, first, T0 + timedelta(minutes=15))

    _park(state_dir, clone, reason="dirty_tree", now=T0 + timedelta(minutes=20))
    # The re-save keeps the first ``since``, still in ISO form (it was written back in the
    # culture's short form, "12/02/2026 03:00:00", before PR-2).
    (row,) = json.loads((state_dir / "dirty-clones.json").read_text(encoding="utf-8")).values()
    assert datetime.fromisoformat(row["since"]) == T0
    again = standing.clone_stops(load_state_files(state_dir), now=T0 + timedelta(minutes=30))
    assert [s.notice_id for s in again] == [s.notice_id for s in first]
    assert (
        plan(again, state=state, failing_sources={}, now=T0 + timedelta(minutes=30)).messages == []
    )


def test_a_clone_released_by_the_wrapper_is_notified_as_cleared(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    clone = tmp_path / "impl"
    clone.mkdir()
    _park(state_dir, clone, reason="wrong_head", now=T0)
    first = standing.clone_stops(load_state_files(state_dir), now=T0 + timedelta(minutes=15))
    state = NoticeState()
    _remember(state, first, T0 + timedelta(minutes=15))

    (state_dir / "dirty-clones.json").write_text("{}", encoding="utf-8")  # released
    gone = standing.clone_stops(load_state_files(state_dir), now=T0 + timedelta(minutes=30))
    (message,) = plan(
        gone, state=state, failing_sources={}, now=T0 + timedelta(minutes=30)
    ).messages
    assert "解消" in message.text


# ── the switch ──────────────────────────────────────────────────────────────────────────

_SWITCH_FUNCS = [
    "Test-NotificationSuppressed",
    "Send-NotificationIfChanged",
    "Test-StallLedgerNotifies",
    "Send-StopNotificationIfChanged",
]

_SWITCH = r"""
$state = @{}
Send-StopNotificationIfChanged -State $state -Key 'k' -Signature 's1' -Message 'm1'
Send-StopNotificationIfChanged -State $state -Key 'k' -Signature 's1' -Message 'm1'
$out = @{ sent = @($script:sent); recorded = $state['k']; log = @($script:logLines) }
$out | ConvertTo-Json -Compress
"""


@pytest.mark.parametrize(
    ("mode", "wrapper_sends"),
    [(None, True), ("shadow", True), ("off", True), ("on", False), (" ON ", False)],
)
def test_the_wrapper_stays_quiet_only_while_the_ledger_notifies(
    mode: str | None, wrapper_sends: bool
) -> None:
    extra = {} if mode is None else {"MINDWIRE_STALL_NOTIFY": mode}
    out = json.loads(_run(_SWITCH_FUNCS, _SWITCH, **extra).strip().splitlines()[-1])
    assert out["recorded"] == "s1"  # recorded either way: switching back does not resend
    assert out["sent"] == (["m1"] if wrapper_sends else [])
    if not wrapper_sends:
        left = [line for line in out["log"] if "left to the stall-ledger" in line]
        assert len(left) == 1  # once per signature, like the notice it replaces


# The notices routed through the switch, and the evidence for each. Adding one here without its
# (a) or (b) evidence is what this test is for.
ROUTED = [
    # (the -Key argument, the notice, its evidence)
    ("$notice.key", "dirty clone, re-judge finds it still dirty", "(b) above"),
    ('"__dirty_clone__/$key"', "dirty clone, the re-judge cannot run", "(b) above"),
    ("$notice.key", "dirty clone, a candidate exits 8", "(b) above"),
    ('"__quarantine_transition__/$k"', "quarantine turns escalated / stale", "(a) msg-10538"),
    ('"__quarantine__/$($cand.key)"', "quarantine of a thread", "(a) msg-10538"),
    # T-transient-naysayer-502-should-not-quarantine D-4: the naysayer-hold cap writes the same
    # quarantine.json record under the same "__quarantine__/<key>" key (held in $nhQuarantineKey),
    # once before the launch (deadline passed while waiting) and once after an exit-16 run.
    ("$nhQuarantineKey", "quarantine of a thread, naysayer hold cap (pre-launch)", "(a) msg-10538"),
    ("$nhQuarantineKey", "quarantine of a thread, naysayer hold cap (exit 16)", "(a) msg-10538"),
    # PR-2b (Takahito 2026-12-04): test_unified_stop_watchdog_pr2b.py is the (b) for each of these.
    ("$notice.key", "git-sync deferred (exit 9)", "(b) pr2b HELD_BACK"),
    ("$notice.key", "ref snapshot unrecorded", "(b) pr2b HELD_BACK"),
    ("$pfNotice.key", "preflight deferred (exit 11)", "(b) pr2b HELD_BACK"),
    ("$prNotice.key", "preflight refused (exit 13)", "(b) pr2b HELD_BACK"),
    ("$envKey", "GitHub credential / permission (env-terminal)", "(b) pr2b HELD_BACK"),
    ("$n.key", "slot wait, only __slot_wait__/ (Send-SlotNotices)", "(b) pr2b slot wait"),
    ("$alert.key", "launch-wait starved", "(b) pr2b launch-wait"),
    ("$script:PreLoopNotifyKey", "pre-loop budget", "(b) pr2b pre-loop"),
    ('"__quarantine_systemic__"', "K failures in one sweep", "(b) pr2b K-budget wave"),
    ("$Key", "machine-caused park, only Test-MachineParkReason", "(b) pr2b machine park"),
]


def test_only_the_notices_with_evidence_go_through_the_switch() -> None:
    text = SWEEP.read_text(encoding="utf-8")
    calls = re.findall(r"^\s*Send-StopNotificationIfChanged -State \$\w+ -Key (\S+)", text, re.M)
    assert sorted(calls) == sorted(key for key, _, _ in ROUTED)
