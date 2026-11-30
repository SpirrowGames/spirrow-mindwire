"""A run whose first spawn was refused before anything started must not count as a launch.

T-naysayer-attestation-preflight-counts-toward-stall — design v2.1 (Bohr msg-10329 v1,
msg-10331 v2, msg-10333 v2.1; go Einstein). The PowerShell side is
tests/Test-SpawnRefusedBeforeStart.ps1. Numbers in the test names follow the design's test list
(D-4'(b) 1-11):

1. each of the naysayer's three pre-start checks, on the run's first spawn → exit 15
2. the proposer was spawned, then the naysayer's attestation fails → exit 1
3. a conductor-relay post landed, then the first spawn is refused → exit 15 (relay is no spawn)
4. a dispatch failed (snapshot) → exit 1
5. an exception without the marker before the handle is returned (a "started, then failed"
   spawn) → exit 1
6. the stop slot has the record but the exception chain lacks the marker → exit 1
9. / 10. ``NoQualifiedAdapterError`` / ``BlankInstanceIdError`` first → 15, after a spawn → 1
11. both keep their ``LookupError`` / ``ValueError`` base
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from test_conductor_core import _ROSTER, _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref
from test_naysayer_sdk_adapter import (
    _BASE_URL,
    _OBLIGATIONS,
    _assistant,
    _ctx,
    _factory,
    _FakeClient,
    _preflight_failing,
    _preflight_ok,
    _result,
    _turn_rows_ok,
)
from test_naysayer_sdk_adapter import _thread_ref as _nay_thread_ref

from spirrow_mindwire import loop_runner
from spirrow_mindwire.adapters import naysayer_sdk
from spirrow_mindwire.adapters.naysayer_sdk import (
    NaysayerSdkAdapter,
    NaysayerSdkSpawnError,
    NaysayerSdkSpawnRefusedError,
)
from spirrow_mindwire.conductor.core import (
    Conductor,
    ConductorStopSlot,
    ConductorStopSnapshot,
)
from spirrow_mindwire.conductor.spawn_refused import (
    SPAWN_REFUSED_BEFORE_START_EXIT_CODE,
    SPAWN_REFUSED_PAYLOAD_PREFIX,
    SpawnRefusedRecord,
    chain_has_spawn_refusal,
    spawn_refused_record,
)
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.dispatcher.core import (
    BlankInstanceIdError,
    Dispatcher,
    NoQualifiedAdapterError,
)
from spirrow_mindwire.dispatcher.registry import InMemoryAdapterRegistry
from spirrow_mindwire.exceptions import (
    AdapterSpawnError,
    AdapterSpawnRefusedError,
    SpawnRefusedBeforeStart,
)
from spirrow_mindwire.magickit.gateway import MagickitChatroomGateway
from spirrow_mindwire.naysayer.preflight import PreflightError as AttestationError
from spirrow_mindwire.value_objects import Role, SessionHandle, ThreadRef

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _attestation_refusal() -> NaysayerSdkSpawnRefusedError:
    try:
        raise AttestationError("backend mismatch: got vllm, expected codex")
    except AttestationError as cause:
        try:
            raise NaysayerSdkSpawnRefusedError("preflight attestation failed") from cause
        except NaysayerSdkSpawnRefusedError as exc:
            return exc


class _RoleFailingDispatcher(_ScriptedDispatcher):
    """Spawns normally, except that the first spawn of ``fail_role`` raises ``failure``."""

    def __init__(
        self,
        mcp: _FakeChatroomMcp,
        replies: dict[Role, list[str]],
        *,
        fail_role: Role,
        failure: BaseException,
    ) -> None:
        super().__init__(mcp, replies)
        self._fail_role = fail_role
        self._failure: BaseException | None = failure

    async def spawn_instance(
        self, thread_ref: ThreadRef, role: Role, instance_id: str
    ) -> SessionHandle:
        if role is self._fail_role and self._failure is not None:
            self.spawns.append((role, instance_id))
            exc, self._failure = self._failure, None
            raise exc
        return await super().spawn_instance(thread_ref, role, instance_id)


def _conductor(mcp: _FakeChatroomMcp, dispatcher: Any, slot: ConductorStopSlot) -> Conductor:
    return Conductor(
        mcp=mcp,
        dispatcher=dispatcher,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        max_rounds=40,
        stop_slot=slot,
    )


async def _run_until_raise(
    mcp: _FakeChatroomMcp, disp: Any, failure: BaseException
) -> ConductorStopSlot:
    slot = ConductorStopSlot()
    with pytest.raises(type(failure)) as ei:
        await _conductor(mcp, disp, slot).run()
    assert ei.value is failure  # propagated unchanged: no wrapping, no retry
    return slot


# --------------------------------------------------------------------------- #
# The marker types
# --------------------------------------------------------------------------- #


def test_marker_hierarchy_keeps_every_existing_base() -> None:
    # 11: the existing ``except`` clauses keep catching them.
    assert issubclass(NoQualifiedAdapterError, LookupError)
    assert issubclass(BlankInstanceIdError, ValueError)
    assert issubclass(NaysayerSdkSpawnRefusedError, NaysayerSdkSpawnError)
    assert issubclass(NaysayerSdkSpawnRefusedError, AdapterSpawnError)
    for cls in (NoQualifiedAdapterError, BlankInstanceIdError, AdapterSpawnRefusedError):
        assert issubclass(cls, SpawnRefusedBeforeStart)
    assert issubclass(NaysayerSdkSpawnRefusedError, AdapterSpawnRefusedError)
    # The plain spawn error (start state unknown) is NOT marked.
    assert not issubclass(NaysayerSdkSpawnError, SpawnRefusedBeforeStart)
    assert not issubclass(AdapterSpawnError, SpawnRefusedBeforeStart)


@pytest.mark.anyio
async def test_dispatcher_refusals_are_marked_and_raised_before_the_adapter() -> None:
    disp = Dispatcher(
        registry=InMemoryAdapterRegistry(), gateway=MagickitChatroomGateway(_FakeChatroomMcp())
    )
    with pytest.raises(ValueError) as blank:
        await disp.spawn_instance(_thread_ref(), Role.PROPOSER, "  ")
    assert isinstance(blank.value, BlankInstanceIdError)
    with pytest.raises(LookupError) as none:
        await disp.spawn_instance(_thread_ref(), Role.NAYSAYER, "Einstein")
    assert isinstance(none.value, NoQualifiedAdapterError)
    assert isinstance(none.value, SpawnRefusedBeforeStart)


@pytest.mark.anyio
async def test_1_no_base_url_is_a_refusal_before_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MINDWIRE_NAYSAYER_BASE_URL", raising=False)
    adapter = NaysayerSdkAdapter(cwd=tmp_path, obligations=_OBLIGATIONS, inference_base_url="")
    with pytest.raises(NaysayerSdkSpawnRefusedError):
        await adapter.spawn(_nay_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert adapter._sessions == {}


@pytest.mark.anyio
async def test_1_failed_attestation_is_a_refusal_before_start(tmp_path: Path) -> None:
    client = _FakeClient([_assistant("x"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_failing(AttestationError("unreachable")),
    )
    with pytest.raises(NaysayerSdkSpawnRefusedError) as ei:
        await adapter.spawn(_nay_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert chain_has_spawn_refusal(ei.value)
    assert adapter._sessions == {} and client.connected is False


@pytest.mark.anyio
async def test_1_command_line_check_is_a_refusal_before_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _too_long(_options: Any) -> int:
        raise ValueError("command line too long")

    monkeypatch.setattr(naysayer_sdk, "check_command_line", _too_long)
    client = _FakeClient([_assistant("x"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    with pytest.raises(NaysayerSdkSpawnRefusedError):
        await adapter.spawn(_nay_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert adapter._sessions == {} and client.connected is False


# --------------------------------------------------------------------------- #
# The conductor's record (D-1'')
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        _attestation_refusal(),
        NaysayerSdkSpawnRefusedError("no inference base URL configured"),
        NoQualifiedAdapterError("no adapter qualified for role 'naysayer'"),
        BlankInstanceIdError("spawn_instance requires a non-empty instance_id"),
    ],
    ids=["attestation", "base-url", "no-qualified-9", "blank-id-10"],
)
async def test_first_spawn_refused_is_recorded(failure: BaseException) -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Einstein")
    disp = _RoleFailingDispatcher(mcp, {}, fail_role=Role.NAYSAYER, failure=failure)

    slot = await _run_until_raise(mcp, disp, failure)

    assert slot.snapshot is None
    assert slot.spawn_refused == SpawnRefusedRecord(
        role="naysayer", exc_type=type(failure).__name__, detail=str(failure)
    )
    assert disp.dispatches == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        _attestation_refusal(),
        NoQualifiedAdapterError("no adapter qualified for role 'naysayer'"),
        BlankInstanceIdError("spawn_instance requires a non-empty instance_id"),
    ],
    ids=["attestation-2", "no-qualified-9", "blank-id-10"],
)
async def test_refusal_after_an_earlier_spawn_is_not_recorded(failure: BaseException) -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content="PR is up.\n\nNEXT: Bohr")
    disp = _RoleFailingDispatcher(
        mcp,
        {Role.PROPOSER: ["design v1\n\nNEXT: Einstein"]},
        fail_role=Role.NAYSAYER,
        failure=failure,
    )

    slot = await _run_until_raise(mcp, disp, failure)

    assert disp.dispatches == [(Role.PROPOSER, "m1")]  # the proposer was spawned and ran
    assert slot.spawn_refused is None


@pytest.mark.anyio
async def test_3_a_relay_post_before_the_refusal_does_not_count_as_a_spawn() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Bohr")
    failure = _attestation_refusal()
    disp = _RoleFailingDispatcher(mcp, {}, fail_role=Role.NAYSAYER, failure=failure)
    slot = ConductorStopSlot()
    conductor = _conductor(mcp, disp, slot)
    posted = await conductor._post_as_conductor_relay("relayed\n\nNEXT: Einstein")
    assert posted.get("msg_id")

    with pytest.raises(NaysayerSdkSpawnRefusedError):
        await conductor.run()

    assert slot.spawn_refused is not None and slot.spawn_refused.role == "naysayer"


@pytest.mark.anyio
async def test_5_an_unmarked_spawn_failure_records_nothing() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design v1\n\nNEXT: Einstein")
    # The shape of "the process started, then the adapter failed before returning the handle".
    failure = NaysayerSdkSpawnError("connected, then the session died before the handle")
    disp = _RoleFailingDispatcher(mcp, {}, fail_role=Role.NAYSAYER, failure=failure)

    slot = await _run_until_raise(mcp, disp, failure)

    assert slot.spawn_refused is None and slot.snapshot is None


def test_record_detail_is_one_line_and_capped() -> None:
    rec = spawn_refused_record("naysayer", RuntimeError("a\n  b " + "x" * 900))
    assert "\n" not in rec.detail and rec.detail.startswith("a b ")
    assert len(rec.detail) == 500


def test_chain_walks_cause_and_context() -> None:
    assert chain_has_spawn_refusal(_attestation_refusal())
    try:
        try:
            raise NoQualifiedAdapterError("none")
        except NoQualifiedAdapterError:
            raise RuntimeError("raised while handling") from None
    except RuntimeError as wrapped:
        # ``from None`` suppresses display only; __context__ still holds the marker.
        assert chain_has_spawn_refusal(wrapped)
    assert not chain_has_spawn_refusal(RuntimeError("plain"))


# --------------------------------------------------------------------------- #
# loop_runner.main → exit 15 (D-2'')
# --------------------------------------------------------------------------- #


def _main_with(
    monkeypatch: pytest.MonkeyPatch,
    *,
    raise_exc: BaseException,
    record: SpawnRefusedRecord | None,
    snapshot: ConductorStopSnapshot | None = None,
) -> None:
    async def _fake_run_conductor(
        _settings: MindwireSettings, *, stop_slot: ConductorStopSlot, **_kw: object
    ) -> None:
        stop_slot.spawn_refused = record
        stop_slot.snapshot = snapshot
        raise raise_exc

    monkeypatch.setattr(loop_runner, "run_conductor", _fake_run_conductor)
    monkeypatch.setattr(loop_runner, "load_settings", lambda: MindwireSettings())
    monkeypatch.setattr("sys.argv", ["mindwire-loop", "--mode", "conductor"])
    loop_runner.main()


_RECORD = SpawnRefusedRecord(
    role="naysayer", exc_type="NaysayerSdkSpawnRefusedError", detail="preflight failed"
)


def test_1_refused_first_spawn_exits_15_with_one_payload_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=_attestation_refusal(), record=_RECORD)
    assert ei.value.code == SPAWN_REFUSED_BEFORE_START_EXIT_CODE == 15
    out = capsys.readouterr().out
    rows = [ln for ln in out.splitlines() if ln.startswith(SPAWN_REFUSED_PAYLOAD_PREFIX)]
    assert len(rows) == 1
    assert json.loads(rows[0][len(SPAWN_REFUSED_PAYLOAD_PREFIX) :]) == _RECORD.payload()
    assert "reason=adapter_error" not in out
    assert "Traceback" in out  # the reason still reaches the log tail above the payload
    assert out.index("Traceback") < out.index(SPAWN_REFUSED_PAYLOAD_PREFIX)


def test_4_a_snapshot_keeps_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = ConductorStopSnapshot(
        rounds=0, last_msg_id="m1", forced=0, forced_saveable=0, error_code="X"
    )
    with pytest.raises(SystemExit) as ei:
        _main_with(monkeypatch, raise_exc=_attestation_refusal(), record=_RECORD, snapshot=snap)
    assert ei.value.code == 1


def test_6_a_record_without_the_marker_on_the_chain_keeps_exit_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exc = RuntimeError("something else ended the run")
    with pytest.raises(RuntimeError) as ei:
        _main_with(monkeypatch, raise_exc=exc, record=_RECORD)
    assert ei.value is exc  # bare raise → exit 1, as before


def test_5_marker_without_the_record_keeps_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    exc = _attestation_refusal()
    with pytest.raises(NaysayerSdkSpawnRefusedError) as ei:
        _main_with(monkeypatch, raise_exc=exc, record=None)
    assert ei.value is exc


def test_exit_code_is_free_and_pinned_to_the_wrapper() -> None:
    from spirrow_mindwire.clone_guard import DIRTY_CLONE_EXIT_CODE
    from spirrow_mindwire.conductor import run_budget, stall, stand_down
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
    }
    assert SPAWN_REFUSED_BEFORE_START_EXIT_CODE not in taken
    assert max(taken) + 1 == SPAWN_REFUSED_BEFORE_START_EXIT_CODE
    sweep = (_REPO_ROOT / "deploy" / "run-conductor-scheduled.ps1").read_text(encoding="utf-8")
    m = re.search(r"^\$SpawnRefusedBeforeStartExitCode\s*=\s*(\d+)\s*$", sweep, re.MULTILINE)
    assert m is not None and int(m.group(1)) == SPAWN_REFUSED_BEFORE_START_EXIT_CODE
    assert f"^{SPAWN_REFUSED_PAYLOAD_PREFIX.strip()}" in sweep
