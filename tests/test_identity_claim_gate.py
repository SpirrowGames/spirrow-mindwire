"""T48 identity exclusive claim, mindwire side (design v6 msg-13874)."""

from __future__ import annotations

import asyncio
import itertools
import logging
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.session_claim_store import ClaimStoreRefused
from spirrow_mindwire.identity.claim_gate import (
    HEARTBEAT_INTERVAL_S,
    HEARTBEAT_LOSS_CODES,
    RECOVER_LIST_COMMAND,
    TOOL_CLAIM,
    TOOL_HEARTBEAT,
    ClaimRequest,
    HeartbeatOutcome,
    HeartbeatSupervisor,
    IdentityClaimGate,
    IdentityClaimStore,
    NoticeKind,
    NotStartedProof,
    Phase,
    heartbeat_succeeded,
    held_notice_kind,
    release_notice,
    run_heartbeat_loop,
)

CLAIM_ID = "claim-7f3a9c0d11"


class _OpenGuard:
    def __init__(self) -> None:
        self.refuse = False

    def secure_dir(self, path: Path) -> None:
        if self.refuse:
            raise ClaimStoreRefused("no")
        path.mkdir(parents=True, exist_ok=True)

    def verify_dir(self, path: Path) -> None:
        pass

    def verify_file(self, path: Path) -> None:
        pass


class _Magickit:
    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, dict(args)))
        # No fallback answer: an unscripted call is a test failure, not a free heartbeat
        # success (PR #797 gate round 1 advisory 4). pytest.fail raises a BaseException,
        # so the gate's ``except Exception`` cannot turn it into a heartbeat ``False``
        # (gate round 2 obj 1); pinned by
        # tests/test_identity_claim_gate.py::test_unscripted_call_escapes_the_gate.
        if not self.answers:
            pytest.fail(f"unscripted Magickit call: {name}")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _ids() -> Any:
    counter = itertools.count(1)
    return lambda: f"req{next(counter)}"


def _gate(
    tmp_path: Path, mk: _Magickit, *, enabled: bool = True, guard: _OpenGuard | None = None
) -> tuple[IdentityClaimGate, IdentityClaimStore]:
    store = IdentityClaimStore(tmp_path, guard=guard or _OpenGuard(), sync_dir=lambda p: None)
    return IdentityClaimGate(
        enabled=enabled, store=store, call_tool=mk, new_request_id=_ids()
    ), store


def _acquire(gate: IdentityClaimGate) -> Any:
    return asyncio.run(
        gate.acquire(project="p", identity="Heisenberg", thread_id="T-x", executor="local")
    )


def _active() -> dict[str, Any]:
    return {"state": "active", "claim_id": CLAIM_ID}


def _hb_ok() -> dict[str, Any]:
    """Magickit's real heartbeat success (spirrow-magickit ``bcc5a185`` ``tools.py:286-288``)."""
    return {"ok": True, "state": "active", "last_heartbeat_at": "2026-12-31T04:00:00.000000Z"}


# 25
def test_disabled_calls_nothing(tmp_path: Path) -> None:
    mk = _Magickit([])
    gate, store = _gate(tmp_path, mk, enabled=False)
    decision = _acquire(gate)
    assert decision.may_spawn
    assert mk.calls == []
    assert store.records() == []


def test_active_records_spawned_before_spawn(tmp_path: Path) -> None:
    mk = _Magickit([_active()])
    gate, store = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.may_spawn
    assert mk.calls == [
        (
            TOOL_CLAIM,
            {
                "request_id": "req1",
                "project": "p",
                "identity": "Heisenberg",
                "thread_id": "T-x",
                "executor": "local",
            },
        )
    ]
    (row,) = store.records()
    assert row.phase is Phase.SPAWNED and row.claim_id == CLAIM_ID


def test_pending_written_before_the_call(tmp_path: Path) -> None:
    seen: list[list[ClaimRequest]] = []
    store = IdentityClaimStore(tmp_path, guard=_OpenGuard(), sync_dir=lambda p: None)

    async def call(name: str, args: dict[str, Any]) -> Any:
        seen.append(store.records())
        return _active()

    gate = IdentityClaimGate(enabled=True, store=store, call_tool=call, new_request_id=_ids())
    assert _acquire(gate).may_spawn
    assert [r.phase for r in seen[0]] == [Phase.PENDING]


def test_unwritable_store_refuses_without_calling(tmp_path: Path) -> None:
    guard = _OpenGuard()
    guard.refuse = True
    mk = _Magickit([_active()])
    gate, _ = _gate(tmp_path, mk, guard=guard)
    decision = _acquire(gate)
    assert not decision.may_spawn and decision.verdict == "refused"
    assert mk.calls == []


# 7 + go advisory 1
@pytest.mark.parametrize(
    "answer",
    [
        {"state": "refused"},
        {"state": "released"},
        {"state": "released_by_human"},
        {"error": "request_id_mismatch"},
    ],
)
def test_refusals_settle_the_row(tmp_path: Path, answer: dict[str, Any]) -> None:
    mk = _Magickit([answer])
    gate, store = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.verdict == "refused" and not decision.may_spawn
    assert [r.phase for r in store.records()] == [Phase.SETTLED]
    assert store.pending() == []
    assert len(mk.calls) == 1


# 26
@pytest.mark.parametrize("exc", [RuntimeError("unknown tool"), ValueError("bad")])
def test_tool_error_does_not_spawn(tmp_path: Path, exc: Exception) -> None:
    mk = _Magickit([exc])
    gate, store = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.verdict == "unknown" and not decision.may_spawn
    # gate #759 obj 7: an error cannot prove no claim was taken, so the row stays pending.
    assert [r.phase for r in store.pending()] == [Phase.PENDING]


@pytest.mark.parametrize("answer", [{"state": []}, {"state": {}}, {"state": "active"}, None])
def test_malformed_answer_stays_pending_and_never_spawns(tmp_path: Path, answer: Any) -> None:
    mk = _Magickit([answer])
    gate, store = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.verdict == "unknown" and not decision.may_spawn
    assert [r.phase for r in store.pending()] == [Phase.PENDING]


def test_short_write_is_completed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os as _os

    real = _os.write

    def short(fd: int, data: Any) -> int:
        return real(fd, bytes(data)[:3])

    monkeypatch.setattr(_os, "write", short)
    store = IdentityClaimStore(tmp_path / "state")
    rec = ClaimRequest("r1", "p", "h", "T-x", "local")
    store.write(rec)
    monkeypatch.setattr(_os, "write", real)
    assert store.load("r1") == rec


def test_zero_progress_write_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os as _os

    monkeypatch.setattr(_os, "write", lambda fd, data: 0)
    store = IdentityClaimStore(tmp_path / "state")
    with pytest.raises(ClaimStoreRefused):
        store.write(ClaimRequest("r1", "p", "h", "T-x", "local"))


def test_unrecognised_answer_does_not_spawn(tmp_path: Path) -> None:
    mk = _Magickit([{"state": "active"}])  # no claim_id
    gate, _ = _gate(tmp_path, mk)
    assert not _acquire(gate).may_spawn


# 24 (gate #759 round 2 obj 4, fix_cut: no automatic resend)
def test_lost_answer_stays_pending_and_is_not_resent(tmp_path: Path) -> None:
    mk = _Magickit([TimeoutError()])
    gate, store = _gate(tmp_path, mk)
    first = _acquire(gate)
    assert first.verdict == "unknown" and not first.may_spawn
    assert [r.phase for r in store.pending()] == [Phase.PENDING]
    assert not hasattr(gate, "resend_pending")
    # A new process over the same store sends nothing on its own.
    IdentityClaimGate(enabled=True, store=store, call_tool=mk, new_request_id=_ids())
    assert len(mk.calls) == 1 and mk.calls[0][0] == TOOL_CLAIM


# gate #759 round 2 obj 2
@pytest.mark.parametrize(
    "answer",
    [
        {"state": "active", "claim_id": CLAIM_ID, "error": "owner_unknown"},
        {"state": "active", "claim_id": CLAIM_ID, "ok": False},
        {"state": "active", "claim_id": CLAIM_ID, "ok": 0},
    ],
)
def test_error_bearing_active_answer_does_not_spawn(tmp_path: Path, answer: dict[str, Any]) -> None:
    gate, store = _gate(tmp_path, _Magickit([answer]))
    decision = _acquire(gate)
    assert decision.verdict == "unknown" and not decision.may_spawn
    assert [r.phase for r in store.pending()] == [Phase.PENDING]


def test_failed_spawned_write_refuses(tmp_path: Path) -> None:
    store = IdentityClaimStore(tmp_path, guard=_OpenGuard(), sync_dir=lambda p: None)
    writes = {"n": 0}
    real_write = store.write

    def flaky(record: ClaimRequest) -> None:
        writes["n"] += 1
        if record.phase is Phase.SPAWNED:
            raise ClaimStoreRefused("disk full")
        real_write(record)

    store.write = flaky  # type: ignore[method-assign]
    gate = IdentityClaimGate(
        enabled=True, store=store, call_tool=_Magickit([_active()]), new_request_id=_ids()
    )
    decision = _acquire(gate)
    assert decision.verdict == "refused" and not decision.may_spawn


# 6' and the no-release rule
def test_release_is_never_called(tmp_path: Path) -> None:
    mk = _Magickit([_active(), _hb_ok()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.request is not None
    assert asyncio.run(gate.heartbeat(decision.request))
    for kind in NoticeKind:
        gate.notice_once(decision.request, kind)
    assert [name for name, _ in mk.calls] == [TOOL_CLAIM, TOOL_HEARTBEAT]


# 27 (local side: the conductor's heartbeat reaches the stored claim)
def test_heartbeat_reads_claim_id_from_the_store(tmp_path: Path) -> None:
    mk = _Magickit([_active(), _hb_ok()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.request is not None
    assert asyncio.run(gate.heartbeat(decision.request))
    assert mk.calls[-1] == (TOOL_HEARTBEAT, {"claim_id": CLAIM_ID})


def test_heartbeat_skips_non_spawned(tmp_path: Path) -> None:
    mk = _Magickit([TimeoutError()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.request is not None
    assert not asyncio.run(gate.heartbeat(decision.request))
    assert len(mk.calls) == 1


# 6' / 8a / Obj-5-1 / Obj-5-2
def test_notice_carries_no_identifiers(tmp_path: Path) -> None:
    mk = _Magickit([_active()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.request is not None
    for kind in NoticeKind:
        text = release_notice(decision.request, kind)
        assert CLAIM_ID not in text and "req1" not in text
        for field in ("project=p", "identity=heisenberg", "thread=T-x", "executor=local"):
            assert field in text


def test_unconfirmed_exit_notice_has_no_release_guidance() -> None:
    req = ClaimRequest("r", "p", "h", "T-x", "local", Phase.SPAWNED, CLAIM_ID)
    text = release_notice(req, NoticeKind.EXIT_UNCONFIRMED)
    assert "終了未確認" in text and "解放しないでください" in text
    assert RECOVER_LIST_COMMAND not in text and "解放待ち" not in text
    for kind in (NoticeKind.NOT_STARTED, NoticeKind.EXIT_CONFIRMED):
        assert RECOVER_LIST_COMMAND in release_notice(req, kind)
    assert "未起動" in release_notice(req, NoticeKind.NOT_STARTED)


def test_notice_once_per_process(tmp_path: Path) -> None:
    req = ClaimRequest(f"r-{tmp_path.name}", "p", "h", "T-x", "local", Phase.SPAWNED, CLAIM_ID)
    gate, _ = _gate(tmp_path, _Magickit([]))
    assert gate.notice_once(req, NoticeKind.EXIT_CONFIRMED) is not None
    assert gate.notice_once(req, NoticeKind.EXIT_CONFIRMED) is None
    # gate #759 obj 10: a second gate in the same process shares the de-duplication.
    other, _ = _gate(tmp_path / "other", _Magickit([]))
    assert other.notice_once(req, NoticeKind.EXIT_CONFIRMED) is None


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": False, "error": "owner_unknown"},
        {},
        None,
        {"unexpected": 1},
        {"ok": None},
        {"ok": 0},
        {"ok": 1},
        {"state": "refused"},
        {"ok": True, "error": "x"},
        {"ok": True, "state": "refused"},
        {"ok": True, "error": {}},
        {"ok": True, "error": None},
        {"ok": True},
        {"ok": True, "state": "stale", "last_heartbeat_at": "t"},
        {"ok": True, "state": "active", "error": "stale"},
        {"ok": False, "error": "stale", "message": "the claim is not active", "state": "released"},
        {"ok": False, "error": "not_owner", "message": "x"},
        {"ok": False, "error": "not_found"},
    ],
)
def test_heartbeat_rejection_is_false(tmp_path: Path, answer: Any) -> None:
    mk = _Magickit([_active(), answer])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert not asyncio.run(gate.heartbeat(decision.request))


def test_unscripted_call_escapes_the_gate(tmp_path: Path) -> None:
    # Script exhausted by acquisition: the extra heartbeat must fail the test, not
    # come back as a heartbeat rejection (PR #797 gate round 2 obj 1).
    mk = _Magickit([_active()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    with pytest.raises(pytest.fail.Exception, match="unscripted Magickit call: identity_heartbeat"):
        asyncio.run(gate.heartbeat(decision.request))


# 28
def test_claim_id_absent_from_repr_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    mk = _Magickit([_active(), RuntimeError(CLAIM_ID)])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert decision.request is not None
    assert not asyncio.run(gate.heartbeat(decision.request))
    assert CLAIM_ID not in repr(decision.request) and "req1" not in repr(decision.request)
    assert CLAIM_ID not in repr(decision)
    assert CLAIM_ID not in caplog.text


def test_config_switch_defaults_off() -> None:
    from spirrow_mindwire.config import ConductorConfig

    assert ConductorConfig().identity_claim_enabled is False
    assert ConductorConfig(identity_claim_enabled=True).identity_claim_enabled is True


@pytest.mark.parametrize("enabled", [False, True])
def test_loop_builds_no_gate_regardless_of_switch(tmp_path: Path, enabled: bool) -> None:
    from spirrow_mindwire.config import MindwireSettings
    from spirrow_mindwire.loop_runner import build_identity_claim_gate

    settings = MindwireSettings.model_validate(
        {
            "paths": {"data_dir": str(tmp_path)},
            "loop": {"repo_dir": str(tmp_path / "clone")},
            "conductor": {"identity_claim_enabled": enabled},
        }
    )

    class _Mcp:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            raise AssertionError("no call expected at build time")

    # gate #759 obj 1-3/5 (fix_cut): the switch cannot enable the incomplete wiring.
    assert build_identity_claim_gate(settings, _Mcp()) is None


@pytest.mark.parametrize(
    ("proof", "exit_confirmed", "expected"),
    [
        (NotStartedProof.BOARD_REFUSED, None, NoticeKind.NOT_STARTED),
        (NotStartedProof.REFUSED_BEFORE_START, None, NoticeKind.NOT_STARTED),
        (NotStartedProof.REFUSED_BEFORE_START, False, NoticeKind.NOT_STARTED),
        (None, True, NoticeKind.EXIT_CONFIRMED),
        (None, False, NoticeKind.EXIT_UNCONFIRMED),
        # No session and no proof (start state unknown) is never "not started" (msg-14215 obj 1).
        (None, None, NoticeKind.EXIT_UNCONFIRMED),
    ],
)
def test_held_notice_kind_boundaries(
    proof: NotStartedProof | None, exit_confirmed: bool | None, expected: NoticeKind
) -> None:
    assert held_notice_kind(not_started=proof, exit_confirmed=exit_confirmed) is expected


@pytest.mark.parametrize("truthy", [1, "true", "yes"])
def test_held_notice_kind_needs_exact_true(truthy: Any) -> None:
    assert held_notice_kind(not_started=None, exit_confirmed=truthy) is NoticeKind.EXIT_UNCONFIRMED


# T48 B §1: the heartbeat check matches Magickit's real answer (B0 msg-15610 item 2)
def test_heartbeat_real_success_shape_is_true(tmp_path: Path) -> None:
    assert heartbeat_succeeded(_hb_ok())
    mk = _Magickit([_active(), _hb_ok()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert asyncio.run(gate.heartbeat(decision.request))


@pytest.mark.parametrize("code", ["stale", "owner_unknown", "not_owner", "not_found"])
def test_heartbeat_known_error_logs_the_code_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, code: str
) -> None:
    caplog.set_level(logging.DEBUG)
    secret = "msg-sentinel-91c2"
    mk = _Magickit([_active(), {"ok": False, "error": code, "message": secret}])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert not asyncio.run(gate.heartbeat(decision.request))
    assert f"heartbeat refused ({code})" in caplog.text
    assert secret not in caplog.text and CLAIM_ID not in caplog.text


def test_heartbeat_unknown_error_logs_bad_answer_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sentinel = "err-sentinel-55d0"
    mk = _Magickit([_active(), {"ok": False, "error": f"weird {sentinel}", "message": sentinel}])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert not asyncio.run(gate.heartbeat(decision.request))
    assert "heartbeat refused (bad_answer)" in caplog.text
    assert sentinel not in caplog.text


# T48-OPEN-1: the refused answer's holder (spirrow-magickit bcc5a185 tools.py:221-236)
def test_refused_answer_carries_holder(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    refused = {
        "ok": True,
        "state": "refused",
        "outcome": "refused",
        "request_id": "req1",
        "holder": {
            "thread_id": "T-holder-sentinel",
            "executor": "exec-holder-sentinel",
            "claimed_at": "t",
            "liveness": "alive",
        },
    }
    gate, _ = _gate(tmp_path, _Magickit([refused]))
    decision = _acquire(gate)
    assert decision.verdict == "refused" and not decision.replayed
    assert decision.holder_thread_id == "T-holder-sentinel"
    assert decision.holder_executor == "exec-holder-sentinel"
    assert "holder-sentinel" not in caplog.text and "holder-sentinel" not in decision.reason


@pytest.mark.parametrize(
    ("answer", "replayed"),
    [
        ({"ok": True, "state": "refused", "outcome": "replayed", "request_id": "req1"}, True),
        ({"ok": True, "state": "refused", "outcome": "refused"}, False),
        ({"ok": True, "state": "refused", "holder": "x"}, False),
        ({"ok": True, "state": "refused", "holder": {"thread_id": "", "executor": 3}}, False),
    ],
)
def test_refused_answer_without_holder(tmp_path: Path, answer: Any, replayed: bool) -> None:
    gate, _ = _gate(tmp_path, _Magickit([answer]))
    decision = _acquire(gate)
    assert decision.verdict == "refused"
    assert decision.holder_thread_id is None and decision.holder_executor is None
    assert decision.replayed is replayed


# T48 increment C1: heartbeat outcome, loop and supervisor (design v3 §2)
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_hb_ok(), HeartbeatOutcome.ALIVE),
        (TimeoutError(), HeartbeatOutcome.TRANSIENT),
        ({"ok": False, "error": "weird"}, HeartbeatOutcome.TRANSIENT),
        ({"ok": True, "state": "stale"}, HeartbeatOutcome.TRANSIENT),
        ({"ok": False, "error": "stale"}, HeartbeatOutcome.LOST),
        ({"ok": False, "error": "not_owner"}, HeartbeatOutcome.LOST),
        ({"ok": False, "error": "not_found"}, HeartbeatOutcome.LOST),
        ({"ok": False, "error": "owner_unknown"}, HeartbeatOutcome.LOST),
    ],
)
def test_heartbeat_check_classifies(tmp_path: Path, answer: Any, expected: Any) -> None:
    mk = _Magickit([_active(), answer])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert asyncio.run(gate.heartbeat_check(decision.request)) is expected
    assert {"stale", "not_owner", "not_found", "owner_unknown"} == HEARTBEAT_LOSS_CODES


def test_heartbeat_check_not_held_sends_nothing(tmp_path: Path) -> None:
    mk = _Magickit([TimeoutError()])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    assert asyncio.run(gate.heartbeat_check(decision.request)) is HeartbeatOutcome.NOT_HELD
    assert len(mk.calls) == 1


class _Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        await asyncio.sleep(0)


def test_heartbeat_loop_continues_on_transient_and_returns_lost(tmp_path: Path) -> None:
    lost = {"ok": False, "error": "owner_unknown"}
    mk = _Magickit([_active(), _hb_ok(), TimeoutError(), {"error": "weird"}, _hb_ok(), lost])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    sleeps = _Sleeps()
    outcome = asyncio.run(run_heartbeat_loop(gate, decision.request, sleep=sleeps))
    assert outcome is HeartbeatOutcome.LOST
    assert [name for name, _ in mk.calls] == [TOOL_CLAIM] + [TOOL_HEARTBEAT] * 5
    assert "identity_release" not in [name for name, _ in mk.calls]


def test_heartbeat_loop_waits_interval_between_calls(tmp_path: Path) -> None:
    mk = _Magickit([_active(), _hb_ok(), {"ok": False, "error": "stale"}])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)
    sleeps = _Sleeps()
    asyncio.run(run_heartbeat_loop(gate, decision.request, sleep=sleeps))
    assert sleeps.waits == [HEARTBEAT_INTERVAL_S, HEARTBEAT_INTERVAL_S]
    assert HEARTBEAT_INTERVAL_S == 60.0


def test_supervisor_reports_lost_without_stop(tmp_path: Path) -> None:
    mk = _Magickit([_active(), {"ok": False, "error": "not_found"}])
    gate, _ = _gate(tmp_path, mk)
    decision = _acquire(gate)

    async def run() -> tuple[Any, Any]:
        sup = HeartbeatSupervisor(gate, decision.request, sleep=_Sleeps())
        first = await sup.start()
        return first, await sup.stop()

    first, after_stop = asyncio.run(run())
    assert first is HeartbeatOutcome.LOST and after_stop is HeartbeatOutcome.LOST


def test_supervisor_stop_waits_for_in_flight_heartbeat(tmp_path: Path) -> None:
    order: list[str] = []
    entered = asyncio.Event()

    async def call(name: str, args: dict[str, Any]) -> Any:
        if name == TOOL_CLAIM:
            return _active()
        order.append("heartbeat-sent")
        entered.set()
        try:
            await asyncio.sleep(3600)
        finally:
            order.append("heartbeat-ended")
        return _hb_ok()

    store = IdentityClaimStore(tmp_path, guard=_OpenGuard(), sync_dir=lambda p: None)
    gate = IdentityClaimGate(enabled=True, store=store, call_tool=call, new_request_id=_ids())
    decision = _acquire(gate)

    async def run() -> Any:
        sup = HeartbeatSupervisor(gate, decision.request, sleep=_Sleeps())
        sup.start()
        await entered.wait()
        result = await sup.stop()
        order.append("release-may-start")
        return result

    assert asyncio.run(run()) is None
    assert order == ["heartbeat-sent", "heartbeat-ended", "release-may-start"]


def test_supervisor_stop_propagates_caller_cancel(tmp_path: Path) -> None:
    # PR #812 gate round 1 Obj 3: a cancel of the caller while stop() waits on the loop's
    # cancellation cleanup is raised, and the loop's task is still drained to its end first.
    entered = asyncio.Event()
    cleanup_gate = asyncio.Event()
    order: list[str] = []

    async def call(name: str, args: dict[str, Any]) -> Any:
        if name == TOOL_CLAIM:
            return _active()
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await cleanup_gate.wait()
            order.append("heartbeat-ended")
            raise
        return _hb_ok()

    store = IdentityClaimStore(tmp_path, guard=_OpenGuard(), sync_dir=lambda p: None)
    gate = IdentityClaimGate(enabled=True, store=store, call_tool=call, new_request_id=_ids())
    decision = _acquire(gate)

    async def run() -> None:
        sup = HeartbeatSupervisor(gate, decision.request, sleep=_Sleeps())
        task = sup.start()
        await entered.wait()
        waiter = asyncio.ensure_future(sup.stop())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        assert not waiter.done()
        cleanup_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert task.done()
        order.append("waiter-cancelled")

    asyncio.run(run())
    assert order == ["heartbeat-ended", "waiter-cancelled"]


@pytest.mark.parametrize("translated", [RuntimeError, TimeoutError])
def test_supervisor_stop_ends_loop_when_rpc_swallows_cancel(
    tmp_path: Path, translated: type[Exception]
) -> None:
    # PR #812 gate round 2 Obj 1: an RPC whose cancellation cleanup raises an ordinary exception
    # is classified TRANSIENT by heartbeat_check; the explicit stop signal still ends the loop,
    # stop() completes, and no further heartbeat is sent. A second heartbeat (the old behaviour)
    # would answer ``stale`` and end the loop as LOST, so the assertions tell the two apart.
    entered = asyncio.Event()
    heartbeats: list[str] = []

    async def call(name: str, args: dict[str, Any]) -> Any:
        if name == TOOL_CLAIM:
            return _active()
        heartbeats.append(name)
        if len(heartbeats) > 1:
            return {"ok": False, "error": "stale"}
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise translated("cancel cleanup failed") from None
        return _hb_ok()

    store = IdentityClaimStore(tmp_path, guard=_OpenGuard(), sync_dir=lambda p: None)
    gate = IdentityClaimGate(enabled=True, store=store, call_tool=call, new_request_id=_ids())
    decision = _acquire(gate)

    async def run() -> tuple[Any, bool]:
        sup = HeartbeatSupervisor(gate, decision.request, sleep=_Sleeps())
        task = sup.start()
        await entered.wait()
        result = await asyncio.wait_for(sup.stop(), timeout=5)
        return result, task.done()

    result, done = asyncio.run(run())
    assert result is None
    assert done
    assert heartbeats == [TOOL_HEARTBEAT]
