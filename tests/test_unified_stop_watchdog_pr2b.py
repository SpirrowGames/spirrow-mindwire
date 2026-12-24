"""T-unified-stop-watchdog PR-2b: the stops the stall-ledger saw only after 6h, seen at once.

Takahito 2026-12-04 ("6h 系はその案で進めて"): the sweep writes what it holds back to
``state/launch-deferred.json`` and the stall-ledger reports it from its next tick; a machine-caused
park is read from ``head_skip.json`` the same way. This file is the (b) evidence (a reproduction
test shows the stall-ledger catches it) for each wrapper notice PR-2b routes through
``Send-StopNotificationIfChanged``: the wrapper's own functions write the state file, lifted out
of the sweep script's AST and run in pwsh, and the stall-ledger's own functions read it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_unified_stop_watchdog_pr2 import SWEEP, _run

from spirrow_mindwire.conductor.head_skip import (
    PERSON_TERMINAL_STOP_REASONS,
    TERMINAL_STOP_REASONS,
)
from spirrow_mindwire.stall_ledger import standing
from spirrow_mindwire.stall_ledger.notify import NoticeState, OpenStop, plan
from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK
from spirrow_mindwire.stall_ledger.reasons import explain_thread, load_state_files
from spirrow_mindwire.stall_ledger.scope import LoopScope

T0 = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)
SCOPE = LoopScope((), ())

_FUNCS = [
    "Save-JsonState",
    "Get-LaunchDeferredCause",
    "ConvertTo-LaunchDeferred",
    "ConvertTo-LaunchDeferredIso",
    "Set-LaunchDeferredRow",
    "Update-LaunchDeferredThreads",
    "Update-LaunchDeferredHost",
    "Save-LaunchDeferred",
]

# One sweep: read the file the way the sweep does, fold this tick in, write it.
_SWEEP = r"""
. (Join-Path $env:MW_T_REPO 'deploy/lib/Lease.ps1')  # the sweep's Get-JsonState
$tick = $env:MW_T_TICK | ConvertFrom-Json -AsHashtable
$state = ConvertTo-LaunchDeferred -State (Get-JsonState -Path $env:MW_T_FILE)
$now = [datetime]::Parse($env:MW_T_NOW, $null, 'RoundtripKind').ToUniversalTime()
if ($tick.pre_loop) {
    Update-LaunchDeferredHost -State $state -Cause 'pre_loop_budget' -Active $true `
        -NowIso $now.ToString('o') -Since $tick.pre_loop `
        -Detail 'pre-loop=412.0s launch budget=300s'
}
$starved = @($tick.starved | ForEach-Object {
    @{ key = $_.key; age = [timespan]::FromMinutes($_.minutes) } })
$cands = @($tick.candidates | ForEach-Object { @{ key = $_ } })
Save-LaunchDeferred -State $state -Path $env:MW_T_FILE -NowUtc $now `
    -Dispositions $tick.dispositions -Candidates $cands -Details $tick.details `
    -Since $tick.since -Starved $starved -SystemicHit $tick.systemic -Heads $tick.heads
"""


def _sweep(
    state_dir: Path,
    now: datetime,
    dispositions: dict[str, str],
    *,
    candidates: list[str] | None = None,
    details: dict[str, str] | None = None,
    since: dict[str, str] | None = None,
    starved: list[dict[str, object]] | None = None,
    systemic: str = "",
    pre_loop: str = "",
    heads: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    state_dir.mkdir(parents=True, exist_ok=True)
    tick = {
        "dispositions": dispositions,
        "candidates": candidates if candidates is not None else list(dispositions),
        "details": details or {},
        "since": since or {},
        "starved": starved or [],
        "systemic": systemic,
        "pre_loop": pre_loop,
        "heads": heads or {},
    }
    path = state_dir / "launch-deferred.json"
    _run(
        _FUNCS,
        _SWEEP,
        MW_T_FILE=str(path),
        MW_T_NOW=now.isoformat(),
        MW_T_TICK=json.dumps(tick),
    )
    data: dict[str, dict[str, str]] = json.loads(path.read_text(encoding="utf-8-sig"))
    return data


def _early(
    state_dir: Path, now: datetime, heads: dict[str, object] | None = None
) -> list[OpenStop]:
    files = load_state_files(state_dir)
    return standing.early_thread_stops(files, heads or {}, scope=SCOPE, now=now)


# ── (b) a thread the sweep holds back ──────────────────────────────────────────────────

# disposition the sweep sets -> the words the stall-ledger then says (the wrapper notice it
# replaces is named in ROUTED in test_unified_stop_watchdog_pr2.py)
HELD_BACK = [
    ("git-sync-deferred", "git-sync", "GitHub との同期 (git-sync) が一時的に失敗"),
    ("ref-snapshot-unrecorded", "ref-snapshot", "ref snapshot を記録できず"),
    ("preflight-deferred", "owner/repo", "起動前の GitHub 確認 (preflight) が一時的に失敗"),
    ("preflight-deferred-skipped", "owner/repo", "起動前の GitHub 確認 (preflight) が一時的に失敗"),
    ("preflight-refused", "attestation", "起動前チェック (preflight) が起動を拒否"),
    ("env-terminal", "environment/credential:401", "GitHub の認証または権限の失敗"),
]


@pytest.mark.parametrize(("disposition", "detail", "words"), HELD_BACK)
def test_a_held_back_thread_is_a_stop_on_the_next_ledger_tick(
    tmp_path: Path, disposition: str, detail: str, words: str
) -> None:
    _sweep(tmp_path, T0, {"p/T-a": disposition}, details={"p/T-a": detail})
    (stop,) = _early(tmp_path, T0 + timedelta(minutes=15))
    assert stop.unit == "thread:p/T-a"
    assert stop.since == T0
    assert words in stop.reason
    assert detail in stop.reason
    got = plan([stop], state=NoticeState(), failing_sources={}, now=T0 + timedelta(minutes=15))
    assert got.first == [stop]


def test_a_slot_wait_opens_after_the_wrappers_30_minutes(tmp_path: Path) -> None:
    waiting = (T0 - timedelta(minutes=10)).isoformat()
    _sweep(
        tmp_path,
        T0,
        {"p/T-a": "slot-waiting"},
        details={"p/T-a": "all_borrowed"},
        since={"p/T-a": waiting},
    )
    assert _early(tmp_path, T0 + timedelta(minutes=15)) == []  # 25 min of waiting
    (stop,) = _early(tmp_path, T0 + timedelta(minutes=21))
    assert stop.since == T0 - timedelta(minutes=10)
    assert "空いた clone slot を待っていて" in stop.reason


def test_a_held_back_thread_stays_one_stop_and_clears_when_it_launches(tmp_path: Path) -> None:
    _sweep(tmp_path, T0, {"p/T-a": "git-sync-deferred"})
    first = _early(tmp_path, T0 + timedelta(minutes=2))
    # Held back again, then not reached: the same stop (the start is kept, written back as ISO).
    _sweep(tmp_path, T0 + timedelta(minutes=2), {"p/T-a": "git-sync-deferred"})
    rows = _sweep(tmp_path, T0 + timedelta(minutes=4), {"p/T-a": "not-reached"})
    assert datetime.fromisoformat(rows["thread:p/T-a"]["since"]) == T0
    again = _early(tmp_path, T0 + timedelta(minutes=15))
    assert [s.notice_id for s in again] == [s.notice_id for s in first]
    state = NoticeState()
    for s in first:
        state.records[s.notice_id] = {"unit": s.unit, "since": s.since.isoformat()}
    # It launches: the row goes, and the stall-ledger says the stop cleared.
    _sweep(tmp_path, T0 + timedelta(minutes=16), {"p/T-a": "worked"})
    gone = _early(tmp_path, T0 + timedelta(minutes=30))
    assert gone == []
    (message,) = plan(
        gone, state=state, failing_sources={}, now=T0 + timedelta(minutes=30)
    ).messages
    assert "解消" in message.text


def test_a_thread_that_leaves_the_candidate_list_takes_its_row_along(tmp_path: Path) -> None:
    _sweep(tmp_path, T0, {"p/T-a": "preflight-refused", "p/T-b": "git-sync-deferred"})
    rows = _sweep(
        tmp_path, T0 + timedelta(minutes=2), {"p/T-b": "not-reached"}, candidates=["p/T-b"]
    )
    assert list(rows) == ["thread:p/T-b"]


def test_another_cause_on_the_same_thread_starts_a_new_stop(tmp_path: Path) -> None:
    _sweep(tmp_path, T0, {"p/T-a": "git-sync-deferred"})
    rows = _sweep(tmp_path, T0 + timedelta(minutes=2), {"p/T-a": "preflight-refused"})
    assert rows["thread:p/T-a"]["cause"] == "preflight_refused"
    assert datetime.fromisoformat(rows["thread:p/T-a"]["since"]) == T0 + timedelta(minutes=2)


# ── (b) causes that hold the whole sweep back ─────────────────────────────────────────


def test_launch_wait_starvation_is_a_stop_until_the_list_empties(tmp_path: Path) -> None:
    starved = [{"key": "p/T-a", "minutes": 400}, {"key": "p/T-b", "minutes": 380}]
    _sweep(tmp_path, T0, {"p/T-a": "not-reached"}, candidates=["p/T-a", "p/T-b"], starved=starved)
    (stop,) = standing.sweep_deferral_stops(load_state_files(tmp_path), now=T0)
    assert stop.unit == "deferred:launch_wait_starved"
    assert stop.since == T0 - timedelta(minutes=400)
    assert "LAUNCH と判定されたのに起動されていない" in stop.reason
    assert "p/T-a, p/T-b" in stop.reason
    _sweep(tmp_path, T0 + timedelta(minutes=2), {}, candidates=["p/T-a"])
    assert standing.sweep_deferral_stops(load_state_files(tmp_path), now=T0) == []


def test_a_k_budget_wave_stays_open_until_a_role_runs_to_the_end(tmp_path: Path) -> None:
    _sweep(tmp_path, T0, {"p/T-a": "failed"}, systemic="failures=2 quarantined=0 retry=2")
    _sweep(tmp_path, T0 + timedelta(minutes=2), {"p/T-a": "not-reached"})  # nothing ran
    (stop,) = standing.sweep_deferral_stops(load_state_files(tmp_path), now=T0)
    assert stop.unit == "deferred:systemic"
    assert "失敗が K 件に達し" in stop.reason
    _sweep(tmp_path, T0 + timedelta(minutes=4), {"p/T-a": "worked"})
    assert standing.sweep_deferral_stops(load_state_files(tmp_path), now=T0) == []


def test_a_pre_loop_budget_alert_is_a_stop_from_its_streak_start(tmp_path: Path) -> None:
    start = (T0 - timedelta(minutes=20)).isoformat()
    _sweep(tmp_path, T0, {}, pre_loop=start)
    (stop,) = standing.sweep_deferral_stops(load_state_files(tmp_path), now=T0)
    assert stop.unit == "deferred:pre_loop_budget"
    assert stop.since == T0 - timedelta(minutes=20)
    # A near level is not an exhausted budget (PR #640 gate round 1, objection 2).
    assert "launch 予算に近づいている (near) か超えている (over)" in stop.reason


# ── (b) a park the conductor wrote, not a person ──────────────────────────────────────


def _park(tmp_path: Path, reason: str, at: str) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    record = {"terminal_stop_reason": reason, "terminal_head_msg_id": at}
    (tmp_path / "head_skip.json").write_text(json.dumps({"T-a": record}), encoding="utf-8")


def _head(msg: str) -> dict[str, object]:
    return {
        "thread:p/T-a": {
            "last_msg_id": msg,
            "posted_at": T0.isoformat(),
            "group": "D",
            "next_token": "human",
        }
    }


@pytest.mark.parametrize("reason", sorted(standing.MACHINE_PARKS))
def test_a_machine_park_is_a_stop_while_its_head_is_unchanged(tmp_path: Path, reason: str) -> None:
    _park(tmp_path, reason, "msg-9")
    (stop,) = _early(tmp_path, T0 + timedelta(minutes=15), _head("msg-9"))
    assert stop.unit == "thread:p/T-a"
    assert stop.since == T0
    assert "駐機" in stop.reason
    assert _early(tmp_path, T0 + timedelta(minutes=30), _head("msg-10")) == []  # someone wrote


def test_a_park_a_person_asked_for_is_not_a_stop(tmp_path: Path) -> None:
    _park(tmp_path, "human", "msg-9")
    assert _early(tmp_path, T0 + timedelta(minutes=15), _head("msg-9")) == []


def test_the_ledgers_own_stop_of_that_thread_gives_way(tmp_path: Path) -> None:
    _park(tmp_path, "stalled_to_human", "msg-9")
    early = _early(tmp_path, T0 + timedelta(hours=7), _head("msg-9"))
    late = OpenStop("thread:p/T-a@epoch", "thread:p/T-a", T0, "human", "理由不明")
    other = OpenStop("thread:p/T-b@epoch", "thread:p/T-b", T0, "human", "理由不明")
    assert standing.merge_early([late, other], early) == [other, *early]


# ── the tables agree ──────────────────────────────────────────────────────────────────


def test_the_machine_parks_are_head_skips_terminal_reasons_and_the_wrappers() -> None:
    assert frozenset(TERMINAL_STOP_REASONS) - PERSON_TERMINAL_STOP_REASONS == standing.MACHINE_PARKS
    assert PERSON_TERMINAL_STOP_REASONS <= TERMINAL_STOP_REASONS
    text = SWEEP.read_text(encoding="utf-8")
    body = text[text.index("function Test-MachineParkReason") :]
    body = body[: body.index("\n}\n")]
    assert set(re.findall(r"'([a-z_]+)'", body)) == set(standing.MACHINE_PARKS)


def test_every_cause_the_sweep_writes_has_words() -> None:
    text = SWEEP.read_text(encoding="utf-8")
    body = text[text.index("function Get-LaunchDeferredCause") :]
    body = body[: body.index("\n}\n")]
    causes = set(re.findall(r"\{ return '([a-z_]+)' \}", body))
    hosts = set(re.findall(r"-Cause '([a-z_]+)'", text))
    assert causes and hosts
    for cause in causes | hosts:
        assert f"deferred_{cause}" in PLAYBOOK, cause


# ── PR #640 gate round 1 ──────────────────────────────────────────────────────────────


def test_the_rows_key_is_the_candidate_key_which_is_the_ledgers_thread_key() -> None:
    """Objection 1: the sweep's candidate key is ``<project>/<thread_id>`` (Read-SweepConfig), so
    ``thread:<key>`` is the ledger's own unit and ``merge_early`` replaces its stop."""
    text = SWEEP.read_text(encoding="utf-8")
    assert 'key       = "$($c.project)/$($c.thread_id)"' in text


def test_a_row_whose_key_names_no_thread_is_not_a_stop(tmp_path: Path) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    row = {"cause": "git_sync", "since": T0.isoformat()}
    (tmp_path / "launch-deferred.json").write_text(
        json.dumps({"thread:p::T-a": row, "thread:p/T-b": row}), encoding="utf-8"
    )
    assert [s.unit for s in _early(tmp_path, T0)] == ["thread:p/T-b"]


def test_a_reason_recorded_on_an_older_head_is_dropped(tmp_path: Path) -> None:
    """Objection 3: held back on msg-1, then the thread moves to msg-2 and is not launched."""
    _sweep(tmp_path, T0, {"p/T-a": "env-terminal"}, heads={"p/T-a": "msg-1"})
    (stop,) = _early(tmp_path, T0 + timedelta(minutes=15), _head_of("msg-1"))
    assert "認証" in stop.reason
    # The ledger alone already ignores it once the head has moved ...
    assert _early(tmp_path, T0 + timedelta(minutes=15), _head_of("msg-2")) == []
    # ... and the sweep drops it on its next tick, even without launching.
    rows = _sweep(tmp_path, T0 + timedelta(minutes=2), {"p/T-a": "held"}, heads={"p/T-a": "msg-2"})
    assert rows == {}


def test_the_ledgers_own_diagnosis_drops_an_old_heads_reason_too(tmp_path: Path) -> None:
    """Round 2: the ordinary (6h) stop of the thread must not name the old reason either."""
    _sweep(tmp_path, T0, {"p/T-a": "env-terminal"}, heads={"p/T-a": "msg-1"})
    files = load_state_files(tmp_path)
    for msg, named in (("msg-1", True), ("msg-2", False)):
        head = _head_of(msg)["thread:p/T-a"]
        assert isinstance(head, dict)
        got = explain_thread("p", "T-a", head=head, files=files, scope=SCOPE, now=T0)
        assert ("認証" in got.reason) is named, msg


def test_the_same_cause_on_a_new_head_starts_a_new_stop(tmp_path: Path) -> None:
    _sweep(tmp_path, T0, {"p/T-a": "git-sync-deferred"}, heads={"p/T-a": "msg-1"})
    rows = _sweep(
        tmp_path,
        T0 + timedelta(minutes=2),
        {"p/T-a": "git-sync-deferred"},
        heads={"p/T-a": "msg-2"},
    )
    assert datetime.fromisoformat(rows["thread:p/T-a"]["since"]) == T0 + timedelta(minutes=2)
    assert rows["thread:p/T-a"]["head"] == "msg-2"


def _head_of(msg: str) -> dict[str, object]:
    return {"thread:p/T-a": {"last_msg_id": msg, "posted_at": T0.isoformat()}}
