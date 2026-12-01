"""PR #626 round 2: a spawn refused before start is a launch deferral, not a quarantine.

T-naysayer-attestation-preflight-counts-toward-stall. Takahito's ruling of 2026-12-02 (on the
auto-remediation design, ruling 2): ``preflight-attestation-failed`` is not quarantined; the
launch is deferred, never counted toward ``launches_same_head``, retried with a growing delay,
and the watchdog notifies once per cause after an hour (and once on recovery).

Pinned here:

* the incident of 2026-12-01 (T-duplicate-dispatch-onto-one-thread-has-no-detector, msg-10503),
  replayed through the real ``head_skip_decide.py``: two refused launches that were counted made
  the first launch after the quarantine clear the third on the same head, and it STALLED without
  spawning; reverted, they leave the count at one;
* gate round 1, objection 1: a refusal after a spawn attempt that timed out is not recorded (the
  timed-out attempt may have started a process), so it keeps exit 1;
* the watchdog's one notice per cause, its threshold, its thread list, and its recovery.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_conductor_core import _FakeChatroomMcp
from test_spawn_refused_before_start import (
    _attestation_refusal,
    _RoleFailingDispatcher,
    _run_until_raise,
)

from spirrow_mindwire.conductor.stall import is_stalled
from spirrow_mindwire.exceptions import AdapterSpawnTimeoutError
from spirrow_mindwire.stall_ledger import standing
from spirrow_mindwire.stall_ledger.notify import NoticeState, plan
from spirrow_mindwire.stall_ledger.reasons import StateFiles, explain_thread
from spirrow_mindwire.stall_ledger.scope import LoopScope
from spirrow_mindwire.value_objects import Role, SessionHandle, ThreadRef

REPO = Path(__file__).resolve().parent.parent
DECIDE = REPO / "scripts" / "head_skip_decide.py"
THREAD = "T-duplicate-dispatch-onto-one-thread-has-no-detector"
HEAD = "msg-10494"
NOW = datetime(2026, 12, 1, 14, 41, tzinfo=UTC)


# ── the 2026-12-01 incident, replayed through head_skip_decide.py ─────────────────────


def _cli(state: Path, mode: str, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    run = subprocess.run(
        [
            sys.executable,
            str(DECIDE),
            "--state-file",
            str(state),
            "--mode",
            mode,
            "--payload",
            json.dumps(payload),
            "--now-iso",
            now.isoformat(),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out: dict[str, Any] = json.loads(run.stdout.strip().splitlines()[-1])
    return out


def _launch(state: Path, now: datetime) -> dict[str, Any]:
    payload = {
        "thread_id": THREAD,
        "head_msg_id": HEAD,
        "token": "heisenberg",
        "token_raw": "Heisenberg",
        "attempts_after": 1,
        "control_state": "run",
        "head_fetched": True,
        "thread_status": "active",
    }
    return _cli(state, "commit-launch", payload, now)


def _stalls(committed: dict[str, Any]) -> bool:
    record = committed["record"]
    return is_stalled(
        launches_same_head=int(record["launches_same_head"]),
        launch_head_msg_id=record["head_msg_id_at_launch"],
        head_msg_id=HEAD,
    )


def test_incident_two_counted_refusals_make_the_next_launch_stall(tmp_path: Path) -> None:
    """What happened: 06:56Z and 07:14Z were refused (exit 1, counted); 14:41Z stalled."""
    state = tmp_path / "head_skip.json"
    _launch(state, NOW - timedelta(hours=7, minutes=45))
    _launch(state, NOW - timedelta(hours=7, minutes=27))
    third = _launch(state, NOW)
    assert third["record"]["launches_same_head"] == 3
    assert _stalls(third)  # msg-10503: STALLED, nothing spawned


def test_reverted_refusals_leave_the_first_real_launch_at_one(tmp_path: Path) -> None:
    """Now: each refused launch is reverted (exit 15), so the head is still on its first launch."""
    state = tmp_path / "head_skip.json"
    for at in (NOW - timedelta(hours=7, minutes=45), NOW - timedelta(hours=7, minutes=27)):
        committed = _launch(state, at)
        _cli(state, "revert-launch", committed, at)
    third = _launch(state, NOW)
    assert third["record"]["launches_same_head"] == 1
    assert not _stalls(third)


# ── gate round 1, objection 1: a timeout first means the start state is unknown ──────


class _TimeoutThenFailDispatcher(_RoleFailingDispatcher):
    """The naysayer's first spawn attempt times out; the retry raises ``failure``."""

    def __init__(self, mcp: _FakeChatroomMcp, failure: BaseException) -> None:
        super().__init__(mcp, {}, fail_role=Role.NAYSAYER, failure=failure)
        self._timed_out = False

    async def spawn_instance(
        self, thread_ref: ThreadRef, role: Role, instance_id: str
    ) -> SessionHandle:
        if role is Role.NAYSAYER and not self._timed_out:
            self._timed_out = True
            self.spawns.append((role, instance_id))
            raise AdapterSpawnTimeoutError(
                "connect timed out", adapter_id="naysayer", timeout_s=1.0
            )
        return await super().spawn_instance(thread_ref, role, instance_id)


@pytest.mark.anyio
async def test_a_refusal_after_a_timed_out_attempt_is_not_recorded() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Einstein")
    failure = _attestation_refusal()
    disp = _TimeoutThenFailDispatcher(mcp, failure)

    slot = await _run_until_raise(mcp, disp, failure)

    assert [r for r, _ in disp.spawns] == [Role.NAYSAYER, Role.NAYSAYER]
    assert slot.spawn_refused is None  # → loop_runner keeps exit 1, the sweep counts it


@pytest.mark.anyio
async def test_a_refusal_on_the_first_attempt_is_still_recorded() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Einstein")
    failure = _attestation_refusal()
    disp = _RoleFailingDispatcher(mcp, {}, fail_role=Role.NAYSAYER, failure=failure)

    slot = await _run_until_raise(mcp, disp, failure)

    assert slot.spawn_refused is not None and slot.spawn_refused.role == "naysayer"


# ── the watchdog: one notice per cause ────────────────────────────────────────────────


def _entry(first: datetime, *, role: str = "naysayer", attempts: int = 4) -> dict[str, Any]:
    return {
        "first_at": first.isoformat(),
        "last_at": (NOW - timedelta(minutes=5)).isoformat(),
        "next_at": (NOW + timedelta(minutes=10)).isoformat(),
        "attempts": attempts,
        "role": role,
        "exc_type": "NaysayerSdkSpawnRefusedError",
        "detail": "preflight attestation failed ... 502: naysayer codex unavailable",
    }


def _files(refused: dict[str, Any]) -> StateFiles:
    return StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={},
        head_skip={},
        inflight={},
        spawn_refused=refused,
    )


def test_refusals_under_an_hour_are_not_a_stop() -> None:
    files = _files({"p/T-a": _entry(NOW - timedelta(minutes=50))})
    assert standing.spawn_refused_stops(files, now=NOW) == []


def test_one_stop_per_cause_lists_the_threads_it_holds_up() -> None:
    files = _files(
        {
            "spirrow-lexora/T-syntax-units-api": _entry(NOW - timedelta(hours=15)),
            f"spirrow-mindwire/{THREAD}": _entry(NOW - timedelta(hours=7, minutes=45)),
            "spirrow-x/T-other-role": _entry(NOW - timedelta(minutes=10), role="implementer"),
        }
    )
    (stop,) = standing.spawn_refused_stops(files, now=NOW)
    assert stop.unit == stop.notice_id == "spawn-refused:naysayer"
    assert stop.since == NOW - timedelta(hours=15)
    assert "naysayer の起動前チェックが拒否を続けている" in stop.reason
    assert "スレッド 2 本" in stop.reason
    assert "spirrow-lexora/T-syntax-units-api" in stop.reason and THREAD in stop.reason
    assert stop.next_action.startswith("tomtebo の直接セッション:")
    assert "隔離はしていない" in stop.next_action


def test_the_cause_is_notified_once_and_its_end_once() -> None:
    files = _files(
        {"p/T-a": _entry(NOW - timedelta(hours=2)), "p/T-b": _entry(NOW - timedelta(hours=1))}
    )
    stops = standing.spawn_refused_stops(files, now=NOW)
    state = NoticeState()
    first = plan(stops, state=state, failing_sources={}, now=NOW)
    assert len(first.first) == 1 and len(first.messages) == 1
    state.records[stops[0].notice_id] = {
        "unit": stops[0].unit,
        "since": stops[0].since.isoformat(),
        "last_sent_at": NOW.isoformat(),
    }
    # One thread recovers, the other is still refused: same notice, nothing new.
    still = standing.spawn_refused_stops(
        _files({"p/T-b": _entry(NOW - timedelta(hours=1))}), now=NOW + timedelta(minutes=15)
    )
    later = plan(still, state=state, failing_sources={}, now=NOW + timedelta(minutes=15))
    assert later.messages == []
    # The last one recovers: one recovery notice.
    done = plan([], state=state, failing_sources={}, now=NOW + timedelta(minutes=30))
    (message,) = done.messages
    assert "起動前の拒否 `naysayer`" in message.text and "解消" in message.text


def test_a_deferred_thread_says_why_it_is_not_running() -> None:
    files = _files({"p/T-a": _entry(NOW - timedelta(hours=7))})
    got = explain_thread("p", "T-a", head=None, files=files, scope=LoopScope((), ()), now=NOW)
    assert got.causes == ("spawn_refused_thread",)
    assert "起動前チェックの拒否で起動を見送っている (naysayer" in got.reason
    assert got.next_action.startswith("ループ:")


def test_the_state_file_is_read(tmp_path: Path) -> None:
    from spirrow_mindwire.stall_ledger.reasons import load_state_files

    (tmp_path / "spawn-refused.json").write_text(
        json.dumps({"p/T-a": _entry(NOW - timedelta(hours=2))}), encoding="utf-8"
    )
    assert "p/T-a" in load_state_files(tmp_path).spawn_refused


def test_an_open_cause_stays_open_while_a_younger_refusal_remains() -> None:
    """Gate round 2, objection 1: A (2h) recovers while B (10 min) is still refused.

    Without continuity the cause would vanish (read as a recovery) and be announced again when B
    reaches an hour. The hour opens the stop; an open stop stays while any refusal remains.
    """
    both = _files(
        {"p/T-a": _entry(NOW - timedelta(hours=2)), "p/T-b": _entry(NOW - timedelta(minutes=10))}
    )
    (opened,) = standing.spawn_refused_stops(both, now=NOW)
    only_b = _files({"p/T-b": _entry(NOW - timedelta(minutes=10))})
    later = NOW + timedelta(minutes=15)
    assert standing.spawn_refused_stops(only_b, now=later) == []  # not yet open: no stop
    (kept,) = standing.spawn_refused_stops(only_b, now=later, open_units={opened.unit})
    assert kept.notice_id == opened.notice_id  # same notice: no recovery, no second "new"
    assert "スレッド 1 本: p/T-b" in kept.reason
    state = NoticeState(
        records={
            opened.notice_id: {
                "unit": opened.unit,
                "since": opened.since.isoformat(),
                "last_sent_at": NOW.isoformat(),
            }
        }
    )
    assert plan([kept], state=state, failing_sources={}, now=later).messages == []


def test_open_units_come_from_the_last_ticks_open_list(tmp_path: Path) -> None:
    from spirrow_mindwire.stall_ledger import resolutions
    from spirrow_mindwire.stall_ledger.notify import OpenStop

    assert resolutions.open_units(tmp_path) == set()
    stop = OpenStop(
        notice_id="spawn-refused:naysayer",
        unit="spawn-refused:naysayer",
        since=NOW,
        next_token=None,
        reason="r",
    )
    resolutions.track(tmp_path, [stop], lines=[], now=NOW)
    assert resolutions.open_units(tmp_path) == {"spawn-refused:naysayer"}
