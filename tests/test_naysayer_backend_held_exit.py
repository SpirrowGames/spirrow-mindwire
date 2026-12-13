"""D-2 / D-3c / D-5 of T-transient-naysayer-502-should-not-quarantine (design v2.1).

Exit 16 only when the exception ending the run IS the ``NaysayerBackendHeld`` object the
conductor recorded (v2.1: no ``__cause__`` / ``__context__`` walk). Tests from msg-11761:

① ``raise StatePersistenceError(...) from held`` ends the run → exit 1
② a failure raised while handling ``held`` (``__context__`` = held) → exit 1
③ each raise site passes the hold up unchanged (spawn preflight, per-turn preflight, gate pass 1;
   the preflight probe itself) and the run exits 16

and the two resume tests from msg-11759 D-3c, plus requirement 4 (nothing posted, no ``attest:``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_conductor_core import (
    _conductor,
    _FakeChatroomMcp,
    _ScriptedDispatcher,
    _ScriptedPrGate,
)
from test_gate_input_driver import _fixture, _settings, _WideGitHub
from test_gate_input_driver import _syntax_unparsed as _gate_syntax_unparsed
from test_naysayer_sdk_adapter import (
    _BASE_URL,
    _OBLIGATIONS,
    _assistant,
    _ctx,
    _event,
    _factory,
    _FakeClient,
    _preflight_ok,
    _result,
    _turn_rows_ok,
)
from test_naysayer_sdk_adapter import _thread_ref as _nay_thread_ref
from test_pr_review_driver import _capture, _FakeLexora, _pr

from spirrow_mindwire import loop_runner
from spirrow_mindwire.adapters.naysayer_sdk import NaysayerSdkAdapter
from spirrow_mindwire.conductor.core import ConductorStopSlot
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.github.client import ReviewEvent
from spirrow_mindwire.lexora.client import LexoraHTTPError
from spirrow_mindwire.lexora.hold import (
    LEXORA_FAILURE_MARKER,
    NAYSAYER_BACKEND_HELD_EXIT_CODE,
    NAYSAYER_HELD_PAYLOAD_MARKER,
    LexoraFailure,
    NaysayerBackendHeld,
)
from spirrow_mindwire.naysayer.pr_review import NaysayerPrReviewDriver
from spirrow_mindwire.naysayer.preflight import PreflightError, attest_backend
from spirrow_mindwire.value_objects import Role, SessionHandle, ThreadRef

pytestmark = pytest.mark.anyio


def _detail(reason: str) -> str:
    return f"naysayer codex unavailable (reason={reason}); this tier has no fallback (codex_only)"


def _http_502(reason: str) -> LexoraHTTPError:
    return LexoraHTTPError(
        f"/v1/chat/completions (naysayer) returned 502: {_detail(reason)}",
        status_code=502,
        detail=_detail(reason),
    )


def _held(reason: str = "quota_hold") -> NaysayerBackendHeld:
    return NaysayerBackendHeld(LexoraFailure(status=502, reason=reason), "naysayer")  # type: ignore[arg-type]


class StatePersistenceError(RuntimeError):
    """Stands in for any non-transparent failure raised after a hold (msg-11760)."""


# --------------------------------------------------------------------------- #
# loop_runner.main: the exit-16 decision is object identity, nothing else
# --------------------------------------------------------------------------- #


def _main_with(
    monkeypatch: pytest.MonkeyPatch,
    *,
    raise_exc: BaseException,
    record: NaysayerBackendHeld | None,
) -> None:
    async def _fake_run_conductor(
        _settings: MindwireSettings, *, stop_slot: ConductorStopSlot, **_kw: object
    ) -> None:
        stop_slot.naysayer_held = record
        raise raise_exc

    monkeypatch.setattr(loop_runner, "run_conductor", _fake_run_conductor)
    monkeypatch.setattr(loop_runner, "load_settings", lambda: MindwireSettings())
    monkeypatch.setattr("sys.argv", ["mindwire-loop", "--mode", "conductor"])
    loop_runner.main()


def _rows(out: str, marker: str) -> list[dict[str, Any]]:
    return [
        json.loads(ln[len(marker) + 1 :]) for ln in out.splitlines() if ln.startswith(marker + " ")
    ]


@pytest.mark.parametrize("reason", ["quota_hold", "failure_hold"])
def test_recorded_held_object_exits_16_with_one_payload_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    held = _held(reason)
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=held, record=held)
    assert ei.value.code == NAYSAYER_BACKEND_HELD_EXIT_CODE == 16
    out = capsys.readouterr().out
    payload = _rows(out, NAYSAYER_HELD_PAYLOAD_MARKER)
    assert len(payload) == 1
    assert payload[0]["lexora_reason"] == reason and payload[0]["role"] == "naysayer"
    assert _rows(out, LEXORA_FAILURE_MARKER) == [
        {"status": 502, "lexora_reason": reason, "hold_until": None}
    ]
    assert "reason=adapter_error" not in out


def test_1_state_persistence_error_from_held_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    held = _held()
    try:
        raise StatePersistenceError("could not save") from held
    except StatePersistenceError as exc:
        wrapped = exc
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=wrapped, record=held)
    assert ei.value.code == 1
    out = capsys.readouterr().out
    assert _rows(out, NAYSAYER_HELD_PAYLOAD_MARKER) == []
    # D-5: the reason is still named for the quarantine record.
    assert _rows(out, LEXORA_FAILURE_MARKER)[0]["lexora_reason"] == "quota_hold"


def test_2_failure_while_handling_held_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    held = _held("failure_hold")
    try:
        try:
            raise held
        except NaysayerBackendHeld:
            raise StatePersistenceError("cleanup failed")  # noqa: B904 — the point of the test
    except StatePersistenceError as exc:
        during = exc
    assert during.__context__ is held and during.__cause__ is None
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=during, record=held)
    assert ei.value.code == 1
    assert _rows(capsys.readouterr().out, NAYSAYER_HELD_PAYLOAD_MARKER) == []


def test_unrecorded_or_other_held_object_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    for record in (None, _held()):
        with pytest.raises(SystemExit) as ei:
            _main_with(monkeypatch, raise_exc=_held(), record=record)
        assert ei.value.code == 1


def test_codex_failed_names_the_reason_on_exit_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # D-5 / requirement 3: a non-transient Lexora failure is quarantined as before, with its reason.
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=_http_502("codex_failed"), record=None)
    assert ei.value.code == 1
    assert _rows(capsys.readouterr().out, LEXORA_FAILURE_MARKER)[0]["lexora_reason"] == (
        "codex_failed"
    )


def test_an_unrelated_failure_keeps_the_bare_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    exc = RuntimeError("unrelated")
    with pytest.raises(RuntimeError) as ei:
        _main_with(monkeypatch, raise_exc=exc, record=None)
    assert ei.value is exc


# --------------------------------------------------------------------------- #
# ③ raise sites: the hold leaves each boundary unchanged
# --------------------------------------------------------------------------- #


class _ProbeClient:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def chat_completion(self, **_kw: Any) -> Any:
        self.calls += 1
        raise self.exc

    async def stats_costs_recent(self, **_kw: Any) -> list[dict[str, Any]]:
        raise AssertionError("never read back after a failed probe")


@pytest.mark.parametrize("reason", ["quota_hold", "failure_hold"])
async def test_preflight_probe_raises_held_on_the_first_hold(reason: str) -> None:
    error = _http_502(reason)
    client = _ProbeClient(error)
    with pytest.raises(NaysayerBackendHeld) as ei:
        await attest_backend(
            base_url=_BASE_URL, tier="naysayer", allowed=frozenset({"codex"}), client=client
        )
    assert client.calls == 1  # no re-probe into the same hold
    assert ei.value.failure.reason == reason
    assert ei.value.__cause__ is error


async def test_preflight_probe_keeps_codex_failed_a_preflight_error() -> None:
    error = _http_502("codex_failed")
    client = _ProbeClient(error)
    with pytest.raises(PreflightError) as ei:
        await attest_backend(
            base_url=_BASE_URL, tier="naysayer", allowed=frozenset({"codex"}), client=client
        )
    assert client.calls > 1  # the existing transport retry is unchanged
    assert ei.value.__cause__ is error  # kept for the D-5 display line


def _held_preflight(held: NaysayerBackendHeld, *, after_ok: int = 0) -> Any:
    calls = {"n": 0}

    async def run() -> Any:
        calls["n"] += 1
        if calls["n"] > after_ok:
            raise held
        return await _preflight_ok()()

    return run


async def test_spawn_preflight_hold_propagates_unchanged(tmp_path: Path) -> None:
    held = _held()
    posted: list[Any] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_held_preflight(held),
        turn_rows=_turn_rows_ok(),
    )
    with pytest.raises(NaysayerBackendHeld) as ei:
        await adapter.spawn(_nay_thread_ref(), Role.NAYSAYER, _ctx(posted))
    assert ei.value is held
    assert posted == []


async def test_per_turn_preflight_hold_propagates_and_posts_nothing(tmp_path: Path) -> None:
    # Requirement 4: the hold is raised before any post, and no attestation exists for the turn.
    held = _held("failure_hold")
    posted: list[Any] = []
    client = _FakeClient([_assistant("VERDICT text"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_held_preflight(held, after_ok=1),  # spawn's dry run passes, the turn's holds
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_nay_thread_ref(), Role.NAYSAYER, _ctx(posted))
    with pytest.raises(NaysayerBackendHeld) as ei:
        await adapter.deliver_event(handle, _event())
    assert ei.value is held
    assert posted == []
    assert adapter.attestation_record(handle) is None
    assert not any("attest:" in getattr(d, "body", "") for d in posted)


async def test_gate_pass1_hold_is_decided_before_r3() -> None:
    # Widened input on, where any other non-timeout 502 is R-3's COMMENT hold (test_ac8).
    raw, head = _fixture(changed=10, total=50)
    error = _http_502("quota_hold")
    lexora = _FakeLexora(raise_exc=error)
    github = _WideGitHub(raw, head)
    posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora,
        github=github,
        widened_input=_settings(3),
        syntax_client=_gate_syntax_unparsed(),
    )
    with pytest.raises(NaysayerBackendHeld) as ei:
        await driver.review(_pr(), post_critique=post)
    assert ei.value.__cause__ is error
    assert posted == []  # no critique posted
    assert github.submitted == []  # no review submitted


async def test_gate_pass1_codex_failed_keeps_r3() -> None:
    raw, head = _fixture(changed=10, total=50)
    lexora = _FakeLexora(raise_exc=_http_502("codex_failed"))
    github = _WideGitHub(raw, head)
    _posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora,
        github=github,
        widened_input=_settings(3),
        syntax_client=_gate_syntax_unparsed(),
    )
    outcome = await driver.review(_pr(), post_critique=post)
    assert outcome.verdict is ReviewEvent.COMMENT  # unchanged R-3 path


# --------------------------------------------------------------------------- #
# Conductor: records the very object, then D-3c resume from the thread head
# --------------------------------------------------------------------------- #


class _HoldOnceDispatcher(_ScriptedDispatcher):
    """Dispatches as scripted, except that ``hold_role``'s first dispatch raises ``held``."""

    def __init__(self, mcp: _FakeChatroomMcp, replies: Any, *, hold_role: Role, held: Any) -> None:
        super().__init__(mcp, replies)
        self._hold_role = hold_role
        self._held = held

    async def dispatch(self, handle: SessionHandle, event: Any) -> None:
        if handle.role is self._hold_role and self._held is not None:
            self.dispatches.append((handle.role, event.payload.msg_id))
            exc, self._held = self._held, None
            raise exc
        await super().dispatch(handle, event)


class _HoldOnceSpawnDispatcher(_ScriptedDispatcher):
    def __init__(self, mcp: _FakeChatroomMcp, held: NaysayerBackendHeld) -> None:
        super().__init__(mcp, {})
        self._held: NaysayerBackendHeld | None = held

    async def spawn_instance(
        self, thread_ref: ThreadRef, role: Role, instance_id: str
    ) -> SessionHandle:
        if role is Role.NAYSAYER and self._held is not None:
            exc, self._held = self._held, None
            raise exc
        return await super().spawn_instance(thread_ref, role, instance_id)


def _with_slot(cond: Any) -> ConductorStopSlot:
    slot = ConductorStopSlot()
    cond._stop_slot = slot
    return slot


async def test_spawn_hold_is_recorded_without_a_spawn_refused_record() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Einstein")
    held = _held()
    cond = _conductor(mcp, _HoldOnceSpawnDispatcher(mcp, held))
    slot = _with_slot(cond)
    with pytest.raises(NaysayerBackendHeld) as ei:
        await cond.run()
    assert ei.value is held
    assert slot.naysayer_held is held
    assert slot.spawn_refused is None and slot.snapshot is None


async def test_resume_1_after_a_proposer_post_only_the_naysayer_runs_again() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Takahito", content="please design\n\nNEXT: Bohr")
    held = _held()
    first = _HoldOnceDispatcher(
        mcp,
        {Role.PROPOSER: ["design v1\n\nNEXT: Einstein"]},
        hold_role=Role.NAYSAYER,
        held=held,
    )
    cond = _conductor(mcp, first)
    slot = _with_slot(cond)
    with pytest.raises(NaysayerBackendHeld):
        await cond.run()
    assert slot.naysayer_held is held and slot.snapshot is None
    proposer_posts = [p for p in mcp.posts if p["author"] == "Bohr"]
    assert len(proposer_posts) == 1

    # Lexora is back: a new run starts from the thread head (Bohr's post).
    second = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["objections: none\n\nNEXT: Bohr"]})
    await _conductor(mcp, second).run()
    assert second.dispatches[0][0] is Role.NAYSAYER
    assert [p for p in mcp.posts if p["author"] == "Bohr"] == proposer_posts  # not re-run
    assert len([p for p in mcp.posts if p["author"] == "Einstein"]) == 1


class _HoldOnceGate(_ScriptedPrGate):
    def __init__(self, mcp: _FakeChatroomMcp, held: NaysayerBackendHeld, *verdicts: Any) -> None:
        super().__init__(mcp, *verdicts)
        self._held: NaysayerBackendHeld | None = held

    async def fire_pr_review(self, **kw: Any) -> Any:
        if self._held is not None:
            self.fired.append(kw["pr_ref"])
            exc, self._held = self._held, None
            raise exc
        return await super().fire_pr_review(**kw)


async def test_resume_2_gate_hold_then_one_review_and_no_implementer() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content="opened the PR\n\nNEXT: pr-review acme/widgets#7")
    held = _held()
    gate = _HoldOnceGate(mcp, held, ReviewEvent.APPROVE)
    disp = _ScriptedDispatcher(mcp, {})
    cond = _conductor(mcp, disp, orchestrator=gate)
    slot = _with_slot(cond)
    with pytest.raises(NaysayerBackendHeld):
        await cond.run()
    assert slot.naysayer_held is held
    assert [p for p in mcp.posts if p["author"] == "pr-gate-relay"] == []

    await _conductor(mcp, disp, orchestrator=gate).run()
    relays = [p for p in mcp.posts if p["author"] == "pr-gate-relay"]
    assert len(relays) == 1  # exactly one review relayed after the hold
    assert disp.dispatches == []  # the implementer was not started


# --- the wrapper half (D-3 / D-4) -----------------------------------------------------------------


def test_exit_16_is_free_and_pinned_to_the_wrapper() -> None:
    """Exit 16 is not taken by any other mindwire-loop exit, and the sweep wrapper's
    ``$NaysayerBackendHeldExitCode`` is the same number, so a held run lands on the wrapper's
    exit-16 branch (tests/Test-NaysayerBackendHeld.ps1 pins that branch) and not on the generic
    retry-then-quarantine path."""
    import re

    from spirrow_mindwire.clone_guard import DIRTY_CLONE_EXIT_CODE
    from spirrow_mindwire.conductor import run_budget, stall, stand_down
    from spirrow_mindwire.conductor.spawn_refused import SPAWN_REFUSED_BEFORE_START_EXIT_CODE
    from spirrow_mindwire.git_sync import GIT_SYNC_DEFERRED_EXIT_CODE
    from spirrow_mindwire.preflight import (
        PREFLIGHT_DEFERRED_EXIT_CODE,
        PREFLIGHT_REFUSED_EXIT_CODE,
    )
    from spirrow_mindwire.slot_continuation import SLOT_CONTINUE_REFUSED_EXIT_CODE
    from spirrow_mindwire.turn_isolation.errors import SECRETS_STOP_EXIT_CODE
    from spirrow_mindwire.turn_ref_snapshot import REF_SNAPSHOT_UNRECORDED_EXIT_CODE

    taken = {
        1,
        2,
        stand_down.STAND_DOWN_EXIT_CODE,
        stall.STALLED_EXIT_CODE,
        run_budget.RUN_TIMEOUT_EXIT_CODE,
        run_budget.RUN_KILLED_EXIT_CODE,
        run_budget.RUN_KILL_UNCONFIRMED_EXIT_CODE,
        DIRTY_CLONE_EXIT_CODE,
        GIT_SYNC_DEFERRED_EXIT_CODE,
        SECRETS_STOP_EXIT_CODE,
        PREFLIGHT_DEFERRED_EXIT_CODE,
        REF_SNAPSHOT_UNRECORDED_EXIT_CODE,
        PREFLIGHT_REFUSED_EXIT_CODE,
        SLOT_CONTINUE_REFUSED_EXIT_CODE,
        SPAWN_REFUSED_BEFORE_START_EXIT_CODE,
    }
    assert NAYSAYER_BACKEND_HELD_EXIT_CODE not in taken
    assert max(taken) + 1 == NAYSAYER_BACKEND_HELD_EXIT_CODE
    repo_root = Path(__file__).resolve().parent.parent
    sweep = (repo_root / "deploy" / "run-conductor-scheduled.ps1").read_text(encoding="utf-8")
    m = re.search(r"^\$NaysayerBackendHeldExitCode\s*=\s*(\d+)\s*$", sweep, re.MULTILINE)
    assert m is not None and int(m.group(1)) == NAYSAYER_BACKEND_HELD_EXIT_CODE
    # The wrapper reads the payload row by the same marker the daemon prints.
    assert f"^{NAYSAYER_HELD_PAYLOAD_MARKER}" in sweep


@pytest.mark.parametrize("reason", ["quota_hold", "failure_hold", "codex_failed"])
def test_d5_failure_class_names_the_lexora_reason(reason: str) -> None:
    """Requirement 3: a quarantine whose tail carries the MINDWIRE_LEXORA_FAILURE line is
    classified lexora_<reason>, not "unknown" — even when an SDK error line follows it."""
    from spirrow_mindwire.lexora.hold import lexora_failure_line
    from spirrow_mindwire.stall_ledger.failure_class import classify_failure

    line = lexora_failure_line(LexoraFailure(status=502, reason=reason))  # type: ignore[arg-type]
    tail = f"some log\n{line}\nClaudeCodeSdkDeliveryError: SDK is_error"
    assert classify_failure(tail) == f"lexora_{reason}"


def test_d5_failure_class_matches_only_the_line_head() -> None:
    """D-5: only the fixed head of our own line is matched — not the marker in the middle of
    another line, and not an unknown reason."""
    from spirrow_mindwire.stall_ledger.failure_class import UNKNOWN_LABEL, classify_failure

    mid = 'echo MINDWIRE_LEXORA_FAILURE {"lexora_reason": "quota_hold"}'
    assert classify_failure(mid) == UNKNOWN_LABEL
    odd = 'MINDWIRE_LEXORA_FAILURE {"hold_until": null, "lexora_reason": "quota", "status": 502}'
    assert classify_failure(odd) == UNKNOWN_LABEL
