"""Conductor ↔ SessionBoard wiring (design v8, PR-B part 2).

Claim before an exit-confirming role's spawn; a refused claim spawns nothing, posts nothing and
stops on NO_PROGRESS; ``run_ended`` only when ``exit_confirmed is True`` — after a returned stop,
and (D8) after a raised or cancelled run, whose cleanup is bounded and re-raises the original.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.conductor import core as core_mod
from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.session_board import (
    END_REASON_DUPLICATE,
    END_REASON_RUN_ENDED,
    TOOL_DECLARE,
    TOOL_LIST,
    SessionBoard,
)
from spirrow_mindwire.dispatcher.core import Dispatcher
from spirrow_mindwire.dispatcher.registry import InMemoryAdapterRegistry
from spirrow_mindwire.ulid_util import new_ulid
from spirrow_mindwire.value_objects import (
    Capability,
    ChatroomEvent,
    HealthStatus,
    Role,
    SessionHandle,
    SessionState,
    ThreadRef,
)

_TS = datetime(2026, 12, 2, tzinfo=UTC)
_ROSTER: Mapping[str, Role] = {
    "Bohr": Role.PROPOSER,
    "Heisenberg": Role.IMPLEMENTER,
    "Einstein": Role.NAYSAYER,
}
_UUID = "11111111-1111-4111-8111-111111111111"
_OTHER = "22222222-2222-4222-8222-222222222222"
_THREAD = "T-cond"


def _thread_ref() -> ThreadRef:
    return ThreadRef(
        project_id="spirrow-mindwire",
        thread_id=_THREAD,
        chatroom_uri=f"magickit://chatroom/thread/{_THREAD}",
    )


class _Chatroom:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []

    def add(self, author: str, content: str) -> None:
        self.messages.append(
            {
                "msg_id": f"m{len(self.messages) + 1}",
                "author": author,
                "content": content,
                "reply_to": None,
                "timestamp": "2026-12-02T00:00:00Z",
            }
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_get_thread":
            return {"messages": list(self.messages)}
        if name == "chatroom_post_message":
            self.posts.append(arguments)
            self.add(arguments["author"], arguments["content"])
            return {"msg": {"msg_id": self.messages[-1]["msg_id"]}}
        raise AssertionError(f"unexpected tool {name!r}")


class _BoardMcp:
    """Fake magickit for the board: answers declare/list from a scripted list of other rows."""

    def __init__(self, *, others: list[dict[str, Any]] | None = None) -> None:
        self.others = others or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name == TOOL_DECLARE:
            return {"status": "declared"}
        if name == TOOL_LIST:
            mine = [
                {
                    "cc_session_uuid": a["cc_session_uuid"],
                    "thread_id": a["thread_id"],
                    "identity": a["identity"],
                    "ended_at": None,
                    "source": "loop",
                }
                for n, a in self.calls
                if n == TOOL_DECLARE and a["kind"] == "start"
            ]
            return {"status": "listed", "items": self.others + mine}
        raise AssertionError(name)

    def ends(self) -> list[dict[str, Any]]:
        return [a for n, a in self.calls if n == TOOL_DECLARE and a["kind"] == "end"]

    def starts(self) -> list[dict[str, Any]]:
        return [a for n, a in self.calls if n == TOOL_DECLARE and a["kind"] == "start"]


class _Dispatcher:
    """Scripted dispatcher with the board slice: only the implementer confirms exit."""

    def __init__(
        self,
        chat: _Chatroom,
        replies: Mapping[Role, list[str]],
        *,
        exit_confirmed: bool | None = True,
        dispatch_raises: bool = False,
    ) -> None:
        self._chat = chat
        self._replies = {r: list(b) for r, b in replies.items()}
        self._exit_confirmed = exit_confirmed
        self._dispatch_raises = dispatch_raises
        self.spawns: list[tuple[Role, str, str | None]] = []
        self.halted: list[Role] = []

    def confirms_exit(self, role: Role) -> bool:
        return role is Role.IMPLEMENTER

    async def spawn_instance(
        self,
        thread_ref: ThreadRef,
        role: Role,
        instance_id: str,
        *,
        cc_session_uuid: str | None = None,
    ) -> SessionHandle:
        self.spawns.append((role, instance_id, cc_session_uuid))
        return SessionHandle(
            session_id=new_ulid(),
            instance_id=instance_id,
            adapter_id="scripted",
            thread_ref=thread_ref,
            role=role,
            started_at=_TS,
        )

    async def dispatch(self, handle: SessionHandle, event: ChatroomEvent) -> None:
        if self._dispatch_raises:
            raise RuntimeError("adapter blew up")
        queue = self._replies.get(handle.role)
        if queue:
            self._chat.add(handle.instance_id, queue.pop(0))

    async def halt(self, handle: SessionHandle) -> None:
        self.halted.append(handle.role)

    async def health(self, handle: SessionHandle) -> HealthStatus:
        return HealthStatus(
            state=SessionState.HALTED,
            last_active_at=_TS,
            error=None,
            details={},
            exit_confirmed=self._exit_confirmed,
        )


def _run(chat: _Chatroom, disp: Any, board_mcp: _BoardMcp | None) -> Any:
    import asyncio

    board = (
        SessionBoard(board_mcp, project="spirrow-mindwire", uuid_factory=lambda: _UUID)
        if board_mcp is not None
        else None
    )
    conductor = Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=board,
    )
    return asyncio.run(conductor.run())


def _human_to_implementer() -> _Chatroom:
    chat = _Chatroom()
    chat.add("human", "approved for implementation\n\nNEXT: Heisenberg")
    return chat


_REPLIES = {
    Role.IMPLEMENTER: ["done\n\nNEXT: Bohr"],
    Role.PROPOSER: ["spec ok\n\nNEXT: human"],
}


def test_clear_claim_spawns_on_declared_uuid_and_ends_run_ended() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp()
    outcome = _run(chat, disp, board)
    assert outcome.rounds >= 2  # the implementer turn ran and the run returned normally
    # Declared before spawn, and the implementer started on the declared uuid.
    assert board.calls[0][0] == TOOL_DECLARE and board.calls[1][0] == TOOL_LIST
    assert (Role.IMPLEMENTER, "Heisenberg", _UUID) in disp.spawns
    # Non-participating roles are spawned the pre-board way and declare nothing.
    assert (Role.PROPOSER, "Bohr", None) in disp.spawns
    assert [s["identity"] for s in board.starts()] == ["Heisenberg"]
    assert disp.halted == [Role.IMPLEMENTER]
    (end,) = board.ends()
    assert end["end_reason"] == END_REASON_RUN_ENDED
    assert end["cc_session_uuid"] == _UUID


@pytest.mark.parametrize("evidence", [False, None])
def test_no_exit_evidence_leaves_row_open(evidence: bool | None) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, exit_confirmed=evidence)
    board = _BoardMcp()
    _run(chat, disp, board)
    assert disp.halted == [Role.IMPLEMENTER]
    assert board.ends() == []


def test_duplicate_spawns_nothing_posts_nothing_and_stops_no_progress() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    other = {
        "cc_session_uuid": _OTHER,
        "thread_id": _THREAD,
        "identity": "Heisenberg",
        "ended_at": None,
        "source": "hook",
    }
    board = _BoardMcp(others=[other])
    outcome = _run(chat, disp, board)
    assert outcome.stop_reason is StopReason.NO_PROGRESS
    assert outcome.last_msg_id == "m1"
    assert disp.spawns == []
    assert chat.posts == []
    assert [e["end_reason"] for e in board.ends()] == [END_REASON_DUPLICATE]


def test_health_read_that_raises_leaves_row_open() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _boom(handle: SessionHandle) -> HealthStatus:
        raise RuntimeError("health unreadable")

    disp.health = _boom  # type: ignore[method-assign]
    board = _BoardMcp()
    _run(chat, disp, board)
    assert disp.halted == [Role.IMPLEMENTER]
    assert board.ends() == []


# --- D8 (T-naysayer-go-to-implementer-stalls-without-stop-record msg-11629 / msg-11631):
# a run whose rounds raise or are cancelled runs the same confirmed-exit cleanup, bounded, and
# re-raises its own exception unchanged.


class _BoomError(RuntimeError):
    pass


def _conductor(chat: _Chatroom, disp: Any, board_mcp: _BoardMcp) -> Conductor:
    return Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=SessionBoard(
            board_mcp, project="spirrow-mindwire", uuid_factory=lambda: _UUID
        ),
    )


def _raising_dispatcher(chat: _Chatroom, **kw: Any) -> tuple[_Dispatcher, _BoomError]:
    disp = _Dispatcher(chat, _REPLIES, **kw)
    err = _BoomError("adapter blew up")

    async def _dispatch(handle: SessionHandle, event: ChatroomEvent) -> None:
        raise err

    disp.dispatch = _dispatch  # type: ignore[method-assign]
    return disp, err


def _left_open(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "session_board.row_left_open" in r.msg]


def test_run_that_raises_ends_confirmed_row_and_reraises() -> None:
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat)
    board = _BoardMcp()
    with pytest.raises(_BoomError) as info:
        _run(chat, disp, board)
    assert info.value is err
    assert disp.halted == [Role.IMPLEMENTER]
    (end,) = board.ends()
    assert end["end_reason"] == END_REASON_RUN_ENDED
    assert end["cc_session_uuid"] == _UUID


@pytest.mark.parametrize("evidence", [False, None])
def test_run_that_raises_without_exit_evidence_logs_row_left_open(
    evidence: bool | None, caplog: pytest.LogCaptureFixture
) -> None:
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat, exit_confirmed=evidence)
    board = _BoardMcp()
    with caplog.at_level(logging.WARNING), pytest.raises(_BoomError) as info:
        _run(chat, disp, board)
    assert info.value is err
    assert disp.halted == [Role.IMPLEMENTER]
    assert board.ends() == []
    (line,) = _left_open(caplog)
    assert _UUID in line and f"exit_confirmed={evidence}" in line


def test_cancelled_run_cleanup_is_bounded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(core_mod, "ABORT_CLEANUP_TIMEOUT_S", 0.05)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    dispatching = asyncio.Event()

    async def _dispatch(handle: SessionHandle, event: ChatroomEvent) -> None:
        dispatching.set()
        await asyncio.Event().wait()

    async def _halt_forever(handle: SessionHandle) -> None:
        await asyncio.Event().wait()

    disp.dispatch = _dispatch  # type: ignore[method-assign]
    disp.halt = _halt_forever  # type: ignore[method-assign]
    board = _BoardMcp()

    async def _main() -> float:
        task = asyncio.create_task(_conductor(chat, disp, board).run())
        await dispatching.wait()
        start = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        return time.monotonic() - start

    with caplog.at_level(logging.WARNING):
        elapsed = asyncio.run(_main())
    assert elapsed < 2.0
    assert board.ends() == []
    (line,) = _left_open(caplog)
    assert _UUID in line and "cleanup=timeout" in line


def test_cleanup_timeout_keeps_original_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(core_mod, "ABORT_CLEANUP_TIMEOUT_S", 0.05)
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat)

    async def _health_forever(handle: SessionHandle) -> HealthStatus:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    disp.health = _health_forever  # type: ignore[method-assign]
    board = _BoardMcp()
    with caplog.at_level(logging.WARNING), pytest.raises(_BoomError) as info:
        _run(chat, disp, board)
    assert info.value is err
    assert type(info.value) is _BoomError
    assert board.ends() == []
    (line,) = _left_open(caplog)
    assert _UUID in line and "cleanup=timeout" in line


def test_cleanup_that_raises_keeps_original_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat)
    board = _BoardMcp()
    conductor = _conductor(chat, disp, board)

    async def _cleanup_raises(
        sessions: dict[str, SessionHandle], *, settled: set[str] | None = None
    ) -> None:
        raise ValueError("cleanup fault")

    monkeypatch.setattr(conductor, "_end_board_sessions", _cleanup_raises)
    with caplog.at_level(logging.WARNING), pytest.raises(_BoomError) as info:
        asyncio.run(conductor.run())
    assert info.value is err
    assert type(info.value) is _BoomError
    assert board.ends() == []
    (line,) = _left_open(caplog)
    assert _UUID in line and "cleanup=ValueError" in line


def test_cleanup_that_swallows_cancel_does_not_hold_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """msg-11700 / msg-11750 §1-4(a): a cleanup that swallows its cancel cannot hold ``run()``.

    The time limit asks the cleanup task to cancel but does not wait for it, so ``run()``
    re-raises the rounds' own exception while the task is still stuck on ``release``.
    """
    monkeypatch.setattr(core_mod, "ABORT_CLEANUP_TIMEOUT_S", 0.05)
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat)
    release = asyncio.Event()
    cancels_swallowed = 0

    real_health = disp.health

    async def _health_stubborn(handle: SessionHandle) -> HealthStatus:
        nonlocal cancels_swallowed
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancels_swallowed += 1
        return await real_health(handle)

    disp.health = _health_stubborn  # type: ignore[method-assign]
    board = _BoardMcp()
    conductor = _conductor(chat, disp, board)

    async def _main() -> None:
        try:
            with pytest.raises(_BoomError) as info:
                await conductor.run()
            assert info.value is err
            assert type(info.value) is _BoomError
            (pending,) = conductor._abort_cleanup_tasks
            assert not pending.done()
            assert pending.cancelling() >= 1  # asked to cancel, not awaited
            assert board.ends() == []
        finally:
            release.set()  # a failed assertion must not leave asyncio.run waiting on the task
        await asyncio.wait({pending}, timeout=5.0)
        assert pending.done()
        assert cancels_swallowed >= 1
        await asyncio.sleep(0)  # let the done callback run
        assert conductor._abort_cleanup_tasks == set()

    with caplog.at_level(logging.INFO):
        asyncio.run(_main())
    (line,) = _left_open(caplog)
    assert _UUID in line and "cleanup=timeout" in line
    # The row reported open at the time limit may still be ended later, on confirmed exit only
    # (msg-11751): row_left_open is the state at that moment, not a final one.
    (end,) = board.ends()
    assert end["end_reason"] == END_REASON_RUN_ENDED


def test_cancel_while_waiting_for_cleanup_keeps_original_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """msg-11749 Obj-1 / msg-11750 §1-4(b): a cancel delivered while ``run()`` waits for the
    cleanup does not replace the rounds' own exception; the cleanup is asked to cancel, its
    unsettled claim logs ``row_left_open … cleanup=interrupted``, and its late fault is read by
    the done callback (no "Task exception was never retrieved")."""
    chat = _human_to_implementer()
    disp, err = _raising_dispatcher(chat)
    board = _BoardMcp()
    conductor = _conductor(chat, disp, board)
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    cancels_swallowed = 0

    async def _cleanup_stubborn_then_fails(
        sessions: dict[str, SessionHandle], *, settled: set[str] | None = None
    ) -> None:
        nonlocal cancels_swallowed
        cleanup_started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancels_swallowed += 1
        raise ValueError("late cleanup fault")

    conductor._end_board_sessions = _cleanup_stubborn_then_fails  # type: ignore[method-assign]
    loop_errors: list[dict[str, Any]] = []

    async def _main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
        run_task = asyncio.create_task(conductor.run())
        try:
            await asyncio.wait_for(cleanup_started.wait(), timeout=5.0)
            (pending,) = conductor._abort_cleanup_tasks
            run_task.cancel()
            with pytest.raises(_BoomError) as info:
                await asyncio.wait_for(run_task, timeout=5.0)
            assert info.value is err
            assert type(info.value) is _BoomError
            assert not pending.done()
            assert pending.cancelling() >= 1  # the child was asked to cancel, not awaited
        finally:
            release.set()  # a failed assertion must not leave asyncio.run waiting on the task
        await asyncio.wait({pending}, timeout=5.0)
        assert pending.done()
        assert cancels_swallowed >= 1
        await asyncio.sleep(0)  # let the done callback run
        assert conductor._abort_cleanup_tasks == set()
        del pending
        import gc

        gc.collect()

    with caplog.at_level(logging.INFO):
        asyncio.run(_main())
    assert loop_errors == []
    (line,) = _left_open(caplog)
    assert _UUID in line and "cleanup=interrupted" in line
    msgs = [r.getMessage() for r in caplog.records]
    assert any(
        "session_board.abort_cleanup_interrupted" in m and "interrupt=CancelledError" in m
        for m in msgs
    )
    assert any(
        "session_board.abort_cleanup_finished result=ValueError" in m and "late cleanup fault" in m
        for m in msgs
    )


def test_returned_stop_takes_no_abort_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop that returns an outcome ends rows exactly as before D8, with no timeout wrapper."""
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp()
    conductor = _conductor(chat, disp, board)

    async def _abort_not_expected(sessions: dict[str, SessionHandle]) -> None:
        raise AssertionError("abort cleanup ran on a returned stop")

    monkeypatch.setattr(conductor, "_end_board_sessions_on_abort", _abort_not_expected)
    outcome = asyncio.run(conductor.run())
    assert outcome.rounds >= 2
    assert disp.halted == [Role.IMPLEMENTER]
    (end,) = board.ends()
    assert end["end_reason"] == END_REASON_RUN_ENDED


def test_no_board_keeps_the_pre_board_spawn() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    outcome = _run(chat, disp, None)
    assert outcome.rounds >= 2
    assert all(uuid is None for _, _, uuid in disp.spawns)
    assert disp.halted == []


def test_board_with_a_dispatcher_lacking_the_slice_is_refused() -> None:
    class _Bare:
        async def spawn_instance(self, *a: Any, **k: Any) -> Any: ...

        async def dispatch(self, *a: Any) -> None: ...

    with pytest.raises(ValueError, match="session_board"):
        Conductor(
            mcp=_Chatroom(),
            dispatcher=_Bare(),
            thread_ref=_thread_ref(),
            roster=_ROSTER,
            naysayer_identity="Einstein",
            session_board=SessionBoard(_BoardMcp(), project="p"),
        )


class _Adapter:
    def __init__(self, *, confirms: bool | None) -> None:
        self.adapter_id = "fake"
        self.capabilities = frozenset(
            {Capability.READ_THREAD, Capability.POST_REPLY, Capability.EXECUTE_CODE}
        )
        if confirms is not None:
            self.confirms_exit = confirms


@pytest.mark.parametrize(("confirms", "expected"), [(True, True), (False, False), (None, False)])
def test_dispatcher_confirms_exit_reads_the_adapter_flag(
    confirms: bool | None, expected: bool
) -> None:
    registry = InMemoryAdapterRegistry()
    registry.register(_Adapter(confirms=confirms))  # type: ignore[arg-type]
    disp = Dispatcher(registry=registry, gateway=object())  # type: ignore[arg-type]
    assert disp.confirms_exit(Role.IMPLEMENTER) is expected
    assert disp.confirms_exit(Role.NAYSAYER) is False


def test_implementer_sdk_adapter_declares_exit_confirmation() -> None:
    from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter

    assert ImplementerSdkAdapter.confirms_exit is True
