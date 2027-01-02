"""Conductor ↔ SessionBoard wiring (design v8, PR-B part 2).

Claim before an exit-confirming role's spawn; a refused claim spawns nothing, posts nothing and
stops on CLAIM_REFUSED (NO_PROGRESS until T-session-board-recover-without-claim-store D-1);
``run_ended`` only when ``exit_confirmed is True`` — whether the rounds returned or raised
(T-session-board-rows-leak-without-host-crash D-1) — and every row left open is reported (D-2).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.conductor import core as core_mod
from spirrow_mindwire.conductor.control import ControlState
from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.head_skip import (
    TERMINAL_STOP_REASONS,
    Decision,
    Record,
    commit_launch,
    commit_terminal,
    decide,
)
from spirrow_mindwire.conductor.session_board import (
    END_REASON_DUPLICATE,
    END_REASON_RUN_ENDED,
    ROW_OPEN_CLEANUP_INCOMPLETE,
    ROW_OPEN_END_UNCONFIRMED,
    ROW_OPEN_EXIT_UNCONFIRMED,
    ROW_OPEN_SPAWN_UNCONFIRMED,
    TOOL_DECLARE,
    TOOL_LIST,
    RowOpenNotice,
    SessionBoard,
)
from spirrow_mindwire.dispatcher.core import Dispatcher
from spirrow_mindwire.dispatcher.registry import InMemoryAdapterRegistry
from spirrow_mindwire.exceptions import SpawnRefusedBeforeStart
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

    def __init__(
        self, *, others: list[dict[str, Any]] | None = None, end_status: str = "declared"
    ) -> None:
        self.others = others or []
        self.end_status = end_status
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name == TOOL_DECLARE:
            if arguments["kind"] == "end":
                return {"status": self.end_status}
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


_TOKEN = "tok-secret-0123456789abcdef"


def _conductor(
    chat: _Chatroom,
    disp: Any,
    board_mcp: _BoardMcp | None,
    sink: list[RowOpenNotice] | None = None,
    control: Any = None,
) -> Conductor:
    board = (
        SessionBoard(
            board_mcp,
            project="spirrow-mindwire",
            uuid_factory=lambda: _UUID,
            token_factory=lambda: _TOKEN,
            row_open_sink=sink.append if sink is not None else None,
        )
        if board_mcp is not None
        else None
    )
    return Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=board,
        control=control,
    )


def _run(
    chat: _Chatroom,
    disp: Any,
    board_mcp: _BoardMcp | None,
    sink: list[RowOpenNotice] | None = None,
) -> Any:
    import asyncio

    return asyncio.run(_conductor(chat, disp, board_mcp, sink).run())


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
    sink: list[RowOpenNotice] = []
    _run(chat, disp, board, sink)
    assert disp.halted == [Role.IMPLEMENTER]
    assert board.ends() == []
    assert [(n.cause, n.exit_confirmed) for n in sink] == [(ROW_OPEN_EXIT_UNCONFIRMED, evidence)]


def test_duplicate_spawns_nothing_posts_nothing_and_stops_claim_refused() -> None:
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
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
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


def test_raised_run_ends_confirmed_and_reraises() -> None:
    """D-1: a run whose rounds raised still ends a row whose session is confirmed gone, and the
    caller sees the run's own exception object."""
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, dispatch_raises=True)
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(RuntimeError, match="adapter blew up"):
        _run(chat, disp, board, sink)
    assert disp.halted == [Role.IMPLEMENTER]
    (end,) = board.ends()
    assert end["end_reason"] == END_REASON_RUN_ENDED
    assert end["cc_session_uuid"] == _UUID
    assert sink == []


@pytest.mark.parametrize("evidence", [False, None])
def test_raised_run_without_exit_evidence_reports_row_open(evidence: bool | None) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, exit_confirmed=evidence, dispatch_raises=True)
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(RuntimeError):
        _run(chat, disp, board, sink)
    assert board.ends() == []
    assert [(n.cc_session_uuid, n.cause, n.exit_confirmed) for n in sink] == [
        (_UUID, ROW_OPEN_EXIT_UNCONFIRMED, evidence)
    ]


def test_cancelled_run_ends_and_reraises_cancel() -> None:
    import asyncio

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    entered = asyncio.Event()

    async def _hang(handle: SessionHandle, event: ChatroomEvent) -> None:
        entered.set()
        await asyncio.sleep(3600)

    disp.dispatch = _hang  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []

    async def _main() -> None:
        task = asyncio.create_task(_conductor(chat, disp, board, sink).run())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_main())
    assert disp.halted == [Role.IMPLEMENTER]
    assert [e["end_reason"] for e in board.ends()] == [END_REASON_RUN_ENDED]
    assert sink == []


def test_cleanup_timeout_reports_and_reraises_original(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    monkeypatch.setattr(core_mod, "BOARD_CLEANUP_TIMEOUT_S", 0.05)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, dispatch_raises=True)

    async def _slow_halt(handle: SessionHandle) -> None:
        await asyncio.sleep(3600)

    disp.halt = _slow_halt  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(RuntimeError, match="adapter blew up"):
        _run(chat, disp, board, sink)
    assert board.ends() == []
    assert [(n.cc_session_uuid, n.cause) for n in sink] == [(_UUID, ROW_OPEN_CLEANUP_INCOMPLETE)]


class _CleanupBoom(BaseException):
    pass


def test_cleanup_that_raises_reports_and_reraises_original() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, dispatch_raises=True)

    async def _boom_halt(handle: SessionHandle) -> None:
        raise _CleanupBoom()

    disp.halt = _boom_halt  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(RuntimeError, match="adapter blew up"):
        _run(chat, disp, board, sink)
    assert board.ends() == []
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_second_cancel_during_cleanup_still_reports_and_reraises_cancel() -> None:
    import asyncio

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    entered = asyncio.Event()
    halting = asyncio.Event()

    async def _hang(handle: SessionHandle, event: ChatroomEvent) -> None:
        entered.set()
        await asyncio.sleep(3600)

    async def _slow_halt(handle: SessionHandle) -> None:
        halting.set()
        await asyncio.sleep(3600)

    disp.dispatch = _hang  # type: ignore[method-assign]
    disp.halt = _slow_halt  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []

    async def _main() -> None:
        task = asyncio.create_task(_conductor(chat, disp, board, sink).run())
        await entered.wait()
        task.cancel()
        await halting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_main())
    assert board.ends() == []
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_spawn_refused_before_start_ends_the_row() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _refuse(*a: Any, **k: Any) -> SessionHandle:
        raise SpawnRefusedBeforeStart("pre-start check refused")

    disp.spawn_instance = _refuse  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(SpawnRefusedBeforeStart):
        _run(chat, disp, board, sink)
    assert [e["end_reason"] for e in board.ends()] == [END_REASON_RUN_ENDED]
    assert sink == []


def test_spawn_of_unknown_start_state_leaves_row_open_and_reports() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _fail(*a: Any, **k: Any) -> SessionHandle:
        raise RuntimeError("spawn failed, process may exist")

    disp.spawn_instance = _fail  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(RuntimeError, match="process may exist"):
        _run(chat, disp, board, sink)
    assert board.ends() == []
    assert [(n.cause, n.exit_confirmed) for n in sink] == [(ROW_OPEN_SPAWN_UNCONFIRMED, None)]


def test_spawn_timeout_then_refused_on_retry_leaves_row_open_and_reports() -> None:
    """PR #691 gate round 2 Obj-2-4: attempt 1 timed out (its process may exist), attempt 2 was
    refused before start. The refusal proves nothing about attempt 1's process, so the row is NOT
    ended: no end declaration, exactly one ``spawn_unconfirmed`` notice. This pins the
    ``attempt == 1`` guard in ``Conductor._spawn`` (dropping it ends the row and fails here)."""
    from spirrow_mindwire.exceptions import AdapterSpawnTimeoutError

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    attempts: list[int] = []

    async def _timeout_then_refuse(*a: Any, **k: Any) -> SessionHandle:
        attempts.append(1)
        if len(attempts) == 1:
            raise AdapterSpawnTimeoutError(
                "adapter.spawn_timeout: test", adapter_id="fault-injection", timeout_s=60.0
            )
        raise SpawnRefusedBeforeStart("pre-start check refused")

    disp.spawn_instance = _timeout_then_refuse  # type: ignore[method-assign]
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []
    with pytest.raises(SpawnRefusedBeforeStart):
        _run(chat, disp, board, sink)
    assert len(attempts) == 2
    assert board.ends() == []
    assert [(n.cause, n.exit_confirmed) for n in sink] == [(ROW_OPEN_SPAWN_UNCONFIRMED, None)]


def test_end_outcome_unknown_twice_reports_end_unconfirmed() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp(end_status="outcome_unknown")
    sink: list[RowOpenNotice] = []
    _run(chat, disp, board, sink)
    assert len(board.ends()) == 2
    assert [(n.cause, n.exit_confirmed) for n in sink] == [(ROW_OPEN_END_UNCONFIRMED, True)]


def test_row_open_notice_has_no_token(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    import json
    import logging

    from spirrow_mindwire.loop_runner import SESSION_BOARD_ROW_OPEN_PREFIX, print_row_open_notice

    caplog.set_level(logging.DEBUG)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, exit_confirmed=None, dispatch_raises=True)
    board_mcp = _BoardMcp()
    board = SessionBoard(
        board_mcp,
        project="spirrow-mindwire",
        uuid_factory=lambda: _UUID,
        token_factory=lambda: _TOKEN,
        row_open_sink=print_row_open_notice,
    )
    conductor = Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=board,
    )
    import asyncio

    with pytest.raises(RuntimeError):
        asyncio.run(conductor.run())
    out = capsys.readouterr().out
    (line,) = [ln for ln in out.splitlines() if ln.startswith(SESSION_BOARD_ROW_OPEN_PREFIX)]
    payload = json.loads(line[len(SESSION_BOARD_ROW_OPEN_PREFIX) :])
    assert payload == {
        "uuid": _UUID,
        "project": "spirrow-mindwire",
        "thread": _THREAD,
        "identity": "Heisenberg",
        "cause": ROW_OPEN_EXIT_UNCONFIRMED,
        "exit_confirmed": None,
    }
    assert _TOKEN not in out
    assert _TOKEN not in caplog.text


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


# --------------------------------------------------------------------------- #
# T-session-board-recover-without-claim-store (Bohr msg-11737 D-1, msg-11739 Obj-1-5 / Obj-1-6)
# --------------------------------------------------------------------------- #

_OPEN_LOOP_ROW = {
    "cc_session_uuid": _OTHER,
    "thread_id": _THREAD,
    "identity": "Heisenberg",
    "ended_at": None,
    "source": "loop",
}


class _StaleBoardMcp(_BoardMcp):
    """The list never shows the row just declared: the claim reads ``stale_read``."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == TOOL_LIST:
            self.calls.append((name, dict(arguments)))
            return {"status": "listed", "items": list(self.others)}
        return await super().call_tool(name, arguments)


def _run_on_head(
    chat: _Chatroom, disp: Any, board_mcp: _BoardMcp, *, launches_same_head: int, head: str
) -> Any:
    import asyncio

    conductor = Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=SessionBoard(
            board_mcp, project="spirrow-mindwire", uuid_factory=lambda: _UUID
        ),
        launches_same_head=launches_same_head,
        launch_head_msg_id=head,
    )
    return asyncio.run(conductor.run())


def test_stop_line_names_verdict_and_holder_not_token(caplog: pytest.LogCaptureFixture) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp(others=[dict(_OPEN_LOOP_ROW)])
    with caplog.at_level(logging.INFO):
        outcome = _run(chat, disp, board)
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    (line,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    assert line.startswith("conductor stopped: reason=claim_refused rounds=0 ")
    assert f" last_msg=m1 claim_verdict=duplicate claim_holder={_OTHER}" in line
    # T-stall-ledger-shows-symptoms-not-roots: every holder with its class, after claim_holder=.
    assert re.search(
        rf" claim_holder={_OTHER} claim_holders={_OTHER}:(local_alive|local_dead|unknown)(\s|$)",
        line,
    )
    # The private token goes to the board with the declare, and to nowhere else.
    (start,) = board.starts()
    token = start["mindwire_session_id"]
    assert token and token not in line
    assert all(token not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("first", ["b\n", "b c", " b", "b\r\nx", "b:local_dead,c"])
def test_unsafe_first_holder_cannot_split_the_stop_line(
    caplog: pytest.LogCaptureFixture, first: str
) -> None:
    """Round-4 gate (Obj-4-1): an unsafe FIRST holder reads ``?`` in ``claim_holder=`` too.

    The whole logged stop line is taken the way the wrapper does (Get-ConductorVerdict keeps the
    physical line holding ``conductor stopped:``), then ``claim_holders=`` is captured with the
    wrapper's own pattern: both holders are still there, the second with its id.
    """
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp(others=[{**_OPEN_LOOP_ROW, "cc_session_uuid": first}, dict(_OPEN_LOOP_ROW)])
    with caplog.at_level(logging.INFO):
        outcome = _run(chat, disp, board)
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    (message,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    physical = [ln for ln in re.split(r"\r\n|\r|\n", message) if "conductor stopped:" in ln]
    assert physical == [message]  # no line break anywhere in the stop line
    line = physical[-1]
    assert " claim_verdict=duplicate claim_holder=? claim_holders=?:" in line
    match = re.search(r"(^|\s)claim_holders=(\S+)", line)
    assert match is not None
    holders = match.group(2).split(",")
    assert len(holders) == 2
    assert holders[0].startswith("?:") and holders[1].startswith(f"{_OTHER}:")


def test_stale_read_stops_claim_refused_with_its_verdict_and_no_holder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    with caplog.at_level(logging.INFO):
        outcome = _run(chat, disp, _StaleBoardMcp())
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert disp.spawns == [] and chat.posts == []
    (line,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    assert " claim_verdict=stale_read" in line.split(" last_msg=m1")[1]
    assert line.endswith(" detail=claim_refused")  # PR-A2: the stop_detail token follows
    assert "claim_holder=" not in line


def test_refused_claim_retries_on_backoff_and_resumes_on_the_same_head_once_the_row_ends() -> None:
    """msg-11739 Obj-1-5: duplicate → claim_refused, not terminal, not counted → the same head
    is LAUNCHed again on the backoff → the row has ended → the claim clears and the role runs.

    Five refused launches in a row: more than the stall threshold, so a counted launch would have
    stood the thread down with a STALLED notice before the row ended.
    """
    chat = _human_to_implementer()
    head = "m1"
    head_body = chat.messages[0]["content"]
    now = _TS
    record: Record | None = None
    board = _BoardMcp(others=[dict(_OPEN_LOOP_ROW)])
    for _ in range(5):
        verdict = decide(
            now=now, head_msg_id=head, head_body=head_body, control_state="run", record=record
        )
        assert verdict.decision is Decision.LAUNCH, verdict.reason
        record = commit_launch(
            now=now, head_msg_id=head, verdict=verdict, control_state="run", prior_record=record
        )
        disp = _Dispatcher(chat, _REPLIES)
        outcome = _run_on_head(
            chat, disp, board, launches_same_head=record.launches_same_head, head=head
        )
        assert outcome.stop_reason is StopReason.CLAIM_REFUSED
        assert outcome.last_msg_id == head
        assert disp.spawns == [] and chat.posts == []
        record = commit_terminal(reason=outcome.stop_reason.value, head_msg_id=head, record=record)
        assert outcome.stop_reason.value not in TERMINAL_STOP_REASONS
        assert record.terminal_stop_reason == "" and record.terminal_head_msg_id == ""
        assert record.launches_same_head == 0
        # Backoff, not a park: the next launch waits for the delay and nothing else.
        early = decide(
            now=now, head_msg_id=head, head_body=head_body, control_state="run", record=record
        )
        assert early.decision is Decision.DEFER
        assert early.eligible_at is not None
        now = early.eligible_at
    assert record is not None and record.launch_attempts == 5

    # The blocking row has ended. Same head, next backoff launch: the claim clears.
    board.others = []
    verdict = decide(
        now=now, head_msg_id=head, head_body=head_body, control_state="run", record=record
    )
    assert verdict.decision is Decision.LAUNCH
    record = commit_launch(
        now=now, head_msg_id=head, verdict=verdict, control_state="run", prior_record=record
    )
    assert record.launches_same_head == 1
    disp = _Dispatcher(chat, _REPLIES)
    outcome = _run_on_head(
        chat, disp, board, launches_same_head=record.launches_same_head, head=head
    )
    assert outcome.stop_reason is not StopReason.CLAIM_REFUSED
    assert (Role.IMPLEMENTER, "Heisenberg", _UUID) in disp.spawns
    # The implementer's turn landed on the thread: the head finally moved.
    assert [m["author"] for m in chat.messages][:2] == ["human", "Heisenberg"]


# --- The end attempt of a raised run as its own task -------------------------------------------
# T-naysayer-go-to-implementer-stalls-without-stop-record msg-13034 §1, msg-13036, msg-13038:
# ``run`` waits for the attempt at most BOARD_CLEANUP_TIMEOUT_S, only the waiter writes
# ``cleanup_incomplete`` (once per claim still pending, with a reason), and ``run`` re-raises the
# original exception object.


def _cleanup_reasons(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str | None]]:
    """``(uuid, reason)`` of every ``cleanup_incomplete`` row_left_open log line, in order."""
    import re

    out: list[tuple[str, str | None]] = []
    for record in caplog.records:
        line = record.getMessage()
        if "session_board.row_left_open" not in line:
            continue
        if f"cause={ROW_OPEN_CLEANUP_INCOMPLETE} " not in line:
            continue
        uuid = re.search(r"uuid=(\S+)", line)
        reason = re.search(r"reason=(\S+)", line)
        assert uuid is not None
        out.append((uuid.group(1), reason.group(1) if reason else None))
    return out


class _StubbornHalt:
    """A halt that swallows every cancel until ``release`` is set; ``then`` runs afterwards."""

    def __init__(self, then: BaseException | None = None) -> None:
        import asyncio

        self.entered = asyncio.Event()
        self.cancel_seen = asyncio.Event()
        self.release = asyncio.Event()
        self._then = then

    async def __call__(self, handle: SessionHandle) -> None:
        import asyncio

        self.entered.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancel_seen.set()
        if self._then is not None:
            raise self._then


def _raising_dispatch(disp: _Dispatcher, exc: BaseException) -> None:
    async def _raise(handle: SessionHandle, event: ChatroomEvent) -> None:
        raise exc

    disp.dispatch = _raise  # type: ignore[method-assign]


async def _drain(conductor: Conductor) -> None:
    import asyncio

    for _ in range(200):
        if not conductor._abort_cleanup_tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("end attempt task still running")


# How long past the configured wait ``run`` may take to come back: scheduling slack only. A
# cleanup that waits for the stubborn halt instead never comes back, and one that waits anywhere
# near the default 30 s bound does not either (PR #727 gate round 1, objection 2).
_RUN_RETURN_MARGIN_S = 2.0


async def _settle(halt: _StubbornHalt, conductor: Conductor, run_task: Any) -> None:
    """Always called from ``finally``: release the stubborn halt, then let ``run`` and every end
    attempt task finish, so a failed assertion cannot leave ``asyncio.run``'s shutdown waiting on
    a task that swallows every cancel. Never raises: the test's own failure stays the reported
    one."""
    import asyncio

    halt.release.set()
    if run_task is not None and not run_task.done():
        await asyncio.wait({run_task}, timeout=5)
        if not run_task.done():
            run_task.cancel()
    pending = set(conductor._abort_cleanup_tasks)
    if pending:
        await asyncio.wait(pending, timeout=5)


async def _run_within(run_task: Any, bound: float) -> BaseException | None:
    """Wait at most ``bound`` for ``run_task`` (an independent deadline); its exception."""
    import asyncio

    done, _ = await asyncio.wait({run_task}, timeout=bound)
    assert run_task in done, f"run did not come back within {bound}s"
    exc: BaseException | None = run_task.exception()
    return exc


def test_cleanup_swallowing_cancel_does_not_hold_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """(a) msg-11700's counter-example: the attempt swallows the cancel and keeps waiting. ``run``
    still returns within the bound (checked against its own deadline), re-raising the same
    exception object; the attempt got the cancel; the claim is reported ``timeout`` once and
    never ``interrupted``."""
    import asyncio

    monkeypatch.setattr(core_mod, "BOARD_CLEANUP_TIMEOUT_S", 0.05)
    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    boom = RuntimeError("adapter blew up")
    _raising_dispatch(disp, boom)
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []

    async def _main() -> None:
        halt = _StubbornHalt()
        disp.halt = halt  # type: ignore[method-assign]
        conductor = _conductor(chat, disp, board, sink)
        run_task = asyncio.create_task(conductor.run())
        try:
            raised = await _run_within(run_task, 0.05 + _RUN_RETURN_MARGIN_S)
            assert raised is boom
            await asyncio.wait_for(halt.cancel_seen.wait(), 1)
            assert len(conductor._abort_cleanup_tasks) == 1  # still running, held strongly
            assert _cleanup_reasons(caplog) == [(_UUID, "timeout")]
        finally:
            await _settle(halt, conductor, run_task)
        await _drain(conductor)

    asyncio.run(_main())
    # After the attempt finished late, still one cleanup_incomplete for the claim.
    assert _cleanup_reasons(caplog) == [(_UUID, "timeout")]
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_cancel_while_waiting_reraises_original_runtime_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(b)/(f) The run raised ``RuntimeError``; a cancel arrives while ``run`` waits for the
    attempt. ``run`` raises that same ``RuntimeError`` object (not ``CancelledError``) well
    before the default bound, the attempt got the cancel, and the claim is reported
    ``interrupted`` once, never ``timeout``."""
    import asyncio

    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    boom = RuntimeError("adapter blew up")
    _raising_dispatch(disp, boom)
    board = _BoardMcp()
    sink: list[RowOpenNotice] = []

    async def _main() -> None:
        halt = _StubbornHalt()
        disp.halt = halt  # type: ignore[method-assign]
        conductor = _conductor(chat, disp, board, sink)
        run_task = asyncio.create_task(conductor.run())
        try:
            await asyncio.wait_for(halt.entered.wait(), _RUN_RETURN_MARGIN_S)
            run_task.cancel()
            raised = await _run_within(run_task, _RUN_RETURN_MARGIN_S)
            assert raised is boom
            await asyncio.wait_for(halt.cancel_seen.wait(), 1)
            assert _cleanup_reasons(caplog) == [(_UUID, "interrupted")]
        finally:
            await _settle(halt, conductor, run_task)
        await _drain(conductor)

    asyncio.run(_main())
    assert _cleanup_reasons(caplog) == [(_UUID, "interrupted")]
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_late_cleanup_exception_is_collected(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """(c) The abandoned attempt later raises out of its outermost frame. The test never awaits
    it: the done callback collects the exception, releases the task, and asyncio reports no
    never-retrieved exception."""
    import asyncio
    import gc

    monkeypatch.setattr(core_mod, "BOARD_CLEANUP_TIMEOUT_S", 0.05)
    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, dispatch_raises=True)
    board = _BoardMcp()
    unhandled: list[dict[str, Any]] = []

    async def _main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: unhandled.append(ctx))
        halt = _StubbornHalt(then=_CleanupBoom())
        disp.halt = halt  # type: ignore[method-assign]
        conductor = _conductor(chat, disp, board)
        run_task = asyncio.create_task(conductor.run())
        try:
            raised = await _run_within(run_task, 0.05 + _RUN_RETURN_MARGIN_S)
            assert isinstance(raised, RuntimeError)
            assert "adapter blew up" in str(raised)
            await asyncio.wait_for(halt.cancel_seen.wait(), 1)
        finally:
            await _settle(halt, conductor, run_task)
        await _drain(conductor)
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(_main())
    gc.collect()
    assert unhandled == []
    assert any(
        "session_board.cleanup_task_raised" in r.getMessage() and "_CleanupBoom" in r.getMessage()
        for r in caplog.records
    )
    assert _cleanup_reasons(caplog) == [(_UUID, "timeout")]


def test_cleanup_task_start_failure_reports_and_reraises_original(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The loop's task factory raises when the end attempt task is created: ``run`` still
    re-raises the run's own exception object, the claim is reported ``failed`` once, the failure
    is logged, and the unscheduled coroutine is closed (no never-awaited warning) (PR #727 gate
    round 1, objection 1)."""
    import asyncio
    import gc
    import warnings

    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    boom = RuntimeError("adapter blew up")
    _raising_dispatch(disp, boom)
    sink: list[RowOpenNotice] = []
    refused_coros: list[Any] = []

    def _factory(loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> Any:
        if getattr(coro, "__qualname__", "").endswith("_end_board_sessions"):
            refused_coros.append(coro)
            raise RuntimeError("task factory refused")
        return asyncio.Task(coro, loop=loop, **kwargs)

    async def _main() -> None:
        asyncio.get_running_loop().set_task_factory(_factory)
        conductor = _conductor(chat, disp, _BoardMcp(), sink)
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(conductor.run(), _RUN_RETURN_MARGIN_S)
        assert raised.value is boom
        assert conductor._abort_cleanup_tasks == set()
        assert conductor._board_claims == {}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(_main())
        gc.collect()
    assert len(refused_coros) == 1
    assert refused_coros[0].cr_frame is None  # closed, never started
    assert not [w for w in caught if "never awaited" in str(w.message)]
    assert any(
        "session_board.cleanup_start_failed" in r.getMessage() and "RuntimeError" in r.getMessage()
        for r in caplog.records
    )
    assert _cleanup_reasons(caplog) == [(_UUID, "failed")]
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_late_attempt_leaves_live_claims_alone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An attempt abandoned on timeout that ends its claim late does not touch the live
    ``_board_claims``: a newer claim for the same identity, taken meanwhile, is still there
    (PR #727 gate round 1, objection 3)."""
    import asyncio

    monkeypatch.setattr(core_mod, "BOARD_CLEANUP_TIMEOUT_S", 0.05)
    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    conductor = _conductor(chat, disp, _BoardMcp(), [])
    conductor._board_claims = {"A": _claim("A", _UUID_A)}
    sessions = {"A": _handle("A", Role.IMPLEMENTER)}
    newer = _claim("A", _UUID_B)

    async def _main() -> None:
        halt = _StubbornHalt()
        disp.halt = halt  # type: ignore[method-assign]
        try:
            await asyncio.wait_for(
                conductor._end_board_sessions_after_raise(sessions), 0.05 + _RUN_RETURN_MARGIN_S
            )
            assert conductor._board_claims == {}
            conductor._board_claims = {"A": newer}
        finally:
            await _settle(halt, conductor, None)
        await _drain(conductor)

    asyncio.run(_main())
    assert conductor._board_claims == {"A": newer}
    assert _cleanup_reasons(caplog) == [(_UUID_A, "timeout")]


def _claim(identity: str, uuid: str) -> Any:
    from spirrow_mindwire.conductor.session_board import ClaimVerdict, SessionClaim

    return SessionClaim(
        verdict=ClaimVerdict.CLEAR,
        cc_session_uuid=uuid,
        thread_id=_THREAD,
        identity=identity,
        mindwire_session_id=_TOKEN,
    )


def _handle(identity: str, role: Role) -> SessionHandle:
    return SessionHandle(
        session_id=new_ulid(),
        instance_id=identity,
        adapter_id="scripted",
        thread_ref=_thread_ref(),
        role=role,
        started_at=_TS,
    )


_UUID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_UUID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
_UUID_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def test_claim_outcomes_split_within_one_attempt(caplog: pytest.LogCaptureFixture) -> None:
    """(d) One attempt, three claims, the task itself ends normally: A's handling raises
    (``cleanup_incomplete`` reason ``failed`` once), B is ended (nothing), C has no exit evidence
    (#691's own ``exit_unconfirmed`` record, no ``cleanup_incomplete``)."""
    import asyncio

    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _health(handle: SessionHandle) -> HealthStatus:
        return HealthStatus(
            state=SessionState.HALTED,
            last_active_at=_TS,
            error=None,
            details={},
            exit_confirmed=handle.instance_id != "C",
        )

    disp.health = _health  # type: ignore[method-assign]
    board_mcp = _BoardMcp()
    sink: list[RowOpenNotice] = []
    conductor = _conductor(chat, disp, board_mcp, sink)
    board = conductor._session_board
    assert board is not None
    real_end = board.end

    async def _end(claim: Any, end_reason: str) -> bool:
        if claim.cc_session_uuid == _UUID_A:
            raise RuntimeError("end blew up")
        return await real_end(claim, end_reason)

    board.end = _end  # type: ignore[method-assign]
    conductor._board_claims = {
        "A": _claim("A", _UUID_A),
        "B": _claim("B", _UUID_B),
        "C": _claim("C", _UUID_C),
    }
    sessions = {i: _handle(i, Role.IMPLEMENTER) for i in ("A", "B", "C")}

    async def _main() -> None:
        await conductor._end_board_sessions_after_raise(sessions)
        await _drain(conductor)

    asyncio.run(_main())
    assert _cleanup_reasons(caplog) == [(_UUID_A, "failed")]
    assert [e["cc_session_uuid"] for e in board_mcp.ends()] == [_UUID_B]
    assert sorted((n.cc_session_uuid, n.cause) for n in sink) == [
        (_UUID_A, ROW_OPEN_CLEANUP_INCOMPLETE),
        (_UUID_C, ROW_OPEN_EXIT_UNCONFIRMED),
    ]
    assert conductor._board_claims == {}


def test_cleanup_task_raising_records_failed(caplog: pytest.LogCaptureFixture) -> None:
    """(d2) The attempt raises out of its outermost frame in time: the claim still pending is
    reported ``failed`` once, and ``run`` re-raises the run's own exception object."""
    import asyncio

    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    boom = RuntimeError("adapter blew up")
    _raising_dispatch(disp, boom)

    async def _boom_halt(handle: SessionHandle) -> None:
        raise _CleanupBoom()

    disp.halt = _boom_halt  # type: ignore[method-assign]
    sink: list[RowOpenNotice] = []

    async def _main() -> None:
        conductor = _conductor(chat, disp, _BoardMcp(), sink)
        with pytest.raises(RuntimeError) as raised:
            await conductor.run()
        assert raised.value is boom
        await _drain(conductor)

    asyncio.run(_main())
    assert _cleanup_reasons(caplog) == [(_UUID, "failed")]
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE]


def test_cleanup_cancelled_before_start_records_cancelled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(e) The attempt task is cancelled before its first step, so its body never runs: the
    waiter still reports each claim ``cancelled`` once."""
    import asyncio

    caplog.set_level(logging.INFO)
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    sink: list[RowOpenNotice] = []
    conductor = _conductor(chat, disp, _BoardMcp(), sink)
    conductor._board_claims = {"A": _claim("A", _UUID_A), "B": _claim("B", _UUID_B)}
    sessions = {i: _handle(i, Role.IMPLEMENTER) for i in ("A", "B")}

    async def _main() -> None:
        task, claims, states = conductor._start_abort_cleanup(sessions)
        assert task is not None
        task.cancel()
        await conductor._await_board_cleanup(task, claims, states)
        await _drain(conductor)

    asyncio.run(_main())
    assert disp.halted == []  # the body never ran
    assert _cleanup_reasons(caplog) == [(_UUID_A, "cancelled"), (_UUID_B, "cancelled")]
    assert [n.cause for n in sink] == [ROW_OPEN_CLEANUP_INCOMPLETE] * 2


def test_claim_refused_after_a_naysayer_go_leaves_its_stop_line_and_posts_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PR-B reproduction (msg-13114 / msg-13538, A4 msg-13119): a naysayer go handing to the
    implementer whose claim is refused stops on ``claim_refused``. The record is the stop line that
    was actually written (RETRY_EVENT_ONLY): nobody is dispatched and nothing is relayed."""
    import asyncio

    from test_conductor_core import _PROCEED, _FakeControl

    chat = _Chatroom()
    chat.add("Einstein", _PROCEED)  # attested, TIER-C-CHECK: none, NEXT: Heisenberg
    disp = _Dispatcher(chat, _REPLIES)
    board = _BoardMcp(others=[dict(_OPEN_LOOP_ROW)])
    conductor = _conductor(chat, disp, board, control=_FakeControl(ControlState.RUN))
    with caplog.at_level(logging.INFO):
        outcome = asyncio.run(conductor.run())
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert disp.spawns == [] and chat.posts == []
    (line,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    assert line.startswith("conductor stopped: reason=claim_refused rounds=0 ")
    assert " last_msg=m1 " in line
    assert line.endswith(" detail=claim_refused")
    assert "go_gate_to_human" not in line


# --- T48 identity claim gate wiring (design v6, msg-13874) ---------------------------------


class _ClaimMcp:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[str] = []

    async def __call__(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append(name)
        return self.answer


class _OpenClaimGuard:
    def secure_dir(self, path: Any) -> None:
        path.mkdir(parents=True, exist_ok=True)

    def verify_dir(self, path: Any) -> None:
        pass

    def verify_file(self, path: Any) -> None:
        pass


def _identity_gate(tmp_path: Any, answer: Any, *, enabled: bool = True) -> tuple[Any, _ClaimMcp]:
    from spirrow_mindwire.identity.claim_gate import IdentityClaimGate, IdentityClaimStore

    mk = _ClaimMcp(answer)
    store = IdentityClaimStore(tmp_path, guard=_OpenClaimGuard(), sync_dir=lambda p: None)
    return IdentityClaimGate(enabled=enabled, store=store, call_tool=mk), mk


def _run_with_identity_gate(chat: _Chatroom, disp: Any, gate: Any) -> Any:
    import asyncio

    conductor = Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        identity_claim_gate=gate,
    )
    return asyncio.run(conductor.run())


def test_identity_claim_refused_spawns_nothing_and_stops_claim_refused(tmp_path: Any) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, mk = _identity_gate(tmp_path, {"state": "refused"})
    outcome = _run_with_identity_gate(chat, disp, gate)
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert disp.spawns == []
    # T48 A3: the one post is the claim-time notice
    # (tests/test_conductor_claim_time_notice.py).
    assert len(chat.posts) == 1
    assert chat.posts[0]["content"].startswith("Conductor notice — identity claim refused")
    assert mk.calls == ["identity_claim"]


def test_identity_claim_active_spawns(tmp_path: Any) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, mk = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    _run_with_identity_gate(chat, disp, gate)
    assert (Role.IMPLEMENTER, "Heisenberg", None) in disp.spawns
    assert "identity_release" not in mk.calls


def test_identity_claim_disabled_gate_calls_nothing(tmp_path: Any) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, mk = _identity_gate(tmp_path, {"state": "refused"}, enabled=False)
    _run_with_identity_gate(chat, disp, gate)
    assert mk.calls == []
    assert (Role.IMPLEMENTER, "Heisenberg", None) in disp.spawns


def _conductor_with_identity_gate(chat: _Chatroom, disp: Any, gate: Any) -> Conductor:
    return Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        identity_claim_gate=gate,
    )


def test_held_claim_kept_for_the_run_without_proof_when_spawned(tmp_path: Any) -> None:
    # T48 A1: a claim whose spawn went ahead carries no "not started" proof.
    import asyncio

    from spirrow_mindwire.identity.claim_gate import held_notice_kind

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, _ = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = _conductor_with_identity_gate(chat, disp, gate)
    asyncio.run(conductor.run())
    held = list(conductor._held_claims.values())
    assert len(held) == len(disp.spawns) >= 1
    assert all(h.not_started is None for h in held)
    assert all(
        held_notice_kind(not_started=h.not_started, exit_confirmed=None).value == "exit_unconfirmed"
        for h in held
    )


def test_held_claim_records_refused_before_start_on_first_attempt(tmp_path: Any) -> None:
    import asyncio

    from spirrow_mindwire.exceptions import SpawnRefusedBeforeStart
    from spirrow_mindwire.identity.claim_gate import NotStartedProof

    class _Refusing(_Dispatcher):
        async def spawn_instance(self, *args: Any, **kwargs: Any) -> SessionHandle:
            raise SpawnRefusedBeforeStart("pre-start check failed")

    chat = _human_to_implementer()
    disp = _Refusing(chat, _REPLIES)
    gate, _ = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = _conductor_with_identity_gate(chat, disp, gate)
    with pytest.raises(SpawnRefusedBeforeStart):
        asyncio.run(conductor.run())
    held = list(conductor._held_claims.values())
    assert [h.not_started for h in held] == [NotStartedProof.REFUSED_BEFORE_START]


def test_held_claim_records_board_refused_when_the_board_refuses(tmp_path: Any) -> None:
    # PR #769 gate round 1 Obj-1-1: an accepted identity claim, then a board refusal (another live
    # row for the same identity). The retained claim carries BOARD_REFUSED and nothing starts.
    import asyncio

    from spirrow_mindwire.identity.claim_gate import NotStartedProof

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    other = {
        "cc_session_uuid": _OTHER,
        "thread_id": _THREAD,
        "identity": "Heisenberg",
        "ended_at": None,
        "source": "hook",
    }
    board = SessionBoard(
        _BoardMcp(others=[other]),
        project="spirrow-mindwire",
        uuid_factory=lambda: _UUID,
        token_factory=lambda: _TOKEN,
    )
    gate, mk = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        session_board=board,
        identity_claim_gate=gate,
    )
    outcome = asyncio.run(conductor.run())
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert mk.calls  # Magickit was called (the identity claim was requested)
    assert disp.spawns == []
    held = list(conductor._held_claims.values())
    assert [h.not_started for h in held] == [NotStartedProof.BOARD_REFUSED]


def test_held_claim_has_no_proof_after_timeout_then_refusal(tmp_path: Any) -> None:
    # PR #769 gate round 1 Obj-1-2: attempt 1 timed out (its process may exist), attempt 2 was
    # refused before start. The refusal proves nothing about attempt 1, so no proof is recorded
    # and the claim classifies as EXIT_UNCONFIRMED without exit evidence. Pins ``attempt == 1``.
    import asyncio

    from spirrow_mindwire.exceptions import AdapterSpawnTimeoutError
    from spirrow_mindwire.identity.claim_gate import NoticeKind, held_notice_kind

    attempts: list[int] = []

    class _TimeoutThenRefuse(_Dispatcher):
        async def spawn_instance(self, *args: Any, **kwargs: Any) -> SessionHandle:
            attempts.append(1)
            if len(attempts) == 1:
                raise AdapterSpawnTimeoutError(
                    "adapter.spawn_timeout: test", adapter_id="fault-injection", timeout_s=60.0
                )
            raise SpawnRefusedBeforeStart("pre-start check refused")

    chat = _human_to_implementer()
    disp = _TimeoutThenRefuse(chat, _REPLIES)
    gate, _ = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = _conductor_with_identity_gate(chat, disp, gate)
    with pytest.raises(SpawnRefusedBeforeStart):
        asyncio.run(conductor.run())
    assert len(attempts) == 2
    held = list(conductor._held_claims.values())
    assert len(held) == 1
    assert held[0].not_started is None
    assert (
        held_notice_kind(not_started=held[0].not_started, exit_confirmed=None)
        is NoticeKind.EXIT_UNCONFIRMED
    )


def test_identity_claim_spawn_starts_heartbeat_and_run_end_stops_it(tmp_path: Any) -> None:
    # T48 C1: a spawn under a held claim starts one heartbeat supervisor for that claim; the run
    # end stops and awaits it (Conductor._stop_heartbeats), so none is left after run().
    import asyncio

    from spirrow_mindwire.identity.claim_gate import HeartbeatSupervisor

    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, _ = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = _conductor_with_identity_gate(chat, disp, gate)
    started: list[str] = []
    stopped: list[str] = []
    orig_start, orig_stop = HeartbeatSupervisor.start, HeartbeatSupervisor.stop

    def _start(self: Any) -> Any:
        started.append(self._request.request_id)
        return orig_start(self)

    async def _stop(self: Any) -> Any:
        stopped.append(self._request.request_id)
        return await orig_stop(self)

    HeartbeatSupervisor.start = _start  # type: ignore[method-assign]
    HeartbeatSupervisor.stop = _stop  # type: ignore[method-assign]
    try:
        asyncio.run(conductor.run())
    finally:
        HeartbeatSupervisor.start = orig_start  # type: ignore[method-assign]
        HeartbeatSupervisor.stop = orig_stop  # type: ignore[method-assign]
    assert started and sorted(started) == sorted(conductor._held_claims)
    assert sorted(stopped) == sorted(started)
    assert conductor._heartbeats == {}
