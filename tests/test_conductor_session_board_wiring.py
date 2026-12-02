"""Conductor ↔ SessionBoard wiring (design v8, PR-B part 2).

Claim before an exit-confirming role's spawn; a refused claim spawns nothing, posts nothing and
stops on NO_PROGRESS; ``run_ended`` only when the run returned and ``exit_confirmed is True``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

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


def test_run_that_raises_ends_nothing() -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES, dispatch_raises=True)
    board = _BoardMcp()
    with pytest.raises(RuntimeError):
        _run(chat, disp, board)
    assert board.ends() == []
    assert disp.halted == []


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
