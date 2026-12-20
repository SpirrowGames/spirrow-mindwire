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
    assert line.endswith(" claim_verdict=stale_read")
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
