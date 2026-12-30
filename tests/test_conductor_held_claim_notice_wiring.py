"""Run-end notice for held identity claims, wired into both ends of ``run()`` (T48 A2b-2b).

Bohr msg-14962 / msg-14964, Einstein's go msg-14965. The normal end came in #783; the raised end
(A2b-2b-2, msg-15334) adds the last three tests. ``_setup`` (from the A2b-1b tests) holds four
claims with complete kinds once the board end has run. The read and the post are replaced by
counting fakes, so each test sees exactly how often the conductor read, posted and logged.

| test | case |
|---|---|
| test_no_held_claim_reads_nothing | no held claim: no read, no post, no log (Obj-1-1 cut) |
| test_latest_role_post_hands_on_posts_notice | rule 7: a participant / pr-review handoff posts |
| test_read_failure_logs_and_posts_nothing | latest message unreadable |
| test_later_post_same_author_logs_and_posts_nothing | lost reply: same author, other id |
| test_incomplete_kinds_logs_once_and_posts_nothing | classification failed |
| test_resolved_thread_logs_once | the post is refused (resolved thread) |
| test_post_failure_logs_once_and_keeps_outcome | the relay post raises (#783 round 1) |
| test_notice_failure_does_not_replace_outcome | the notice step raises |
| test_raised_end_post_failure_keeps_original_exception | raised end: post raises B, A kept |
| test_raised_end_notice_raising_keeps_original_exception | raised end: notice raises or cancels |
| test_notice_called_once_per_run | at most one call per run; none on a cancel |
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from test_conductor_held_claim_kinds import _setup

from spirrow_mindwire.conductor import core as core_mod
from spirrow_mindwire.conductor.core import Conductor
from spirrow_mindwire.identity.claim_gate import NoticeKind
from spirrow_mindwire.value_objects import SessionHandle

_ROLE = "Heisenberg"
_COUNTS = "identity_claim.held_at_run_end not_started=1 exit_confirmed=1 exit_unconfirmed=2"
_NOTICE_LOGS = ("identity_claim.held_at_run_end", "identity_claim.notice")


class _Fakes:
    def __init__(self, messages: list[dict[str, Any]] | None, posted_id: str = "msg-900") -> None:
        self.messages = messages
        self.posted_id = posted_id
        self.reads = 0
        self.posts: list[str] = []
        self.post_exc: BaseException | None = None

    def install(self, conductor: Conductor) -> None:
        async def _read() -> tuple[list[dict[str, Any]], int | None, str | None]:
            self.reads += 1
            if self.messages is None:
                raise ValueError("read failed")
            return self.messages, len(self.messages), None

        async def _post(body: str) -> dict[str, Any]:
            self.posts.append(body)
            if self.post_exc is not None:
                raise self.post_exc
            return {"msg_id": self.posted_id}

        conductor._read_thread_for_stop = _read  # type: ignore[method-assign]
        conductor._post_as_conductor_relay = _post  # type: ignore[method-assign]


def _msg(msg_id: str, content: str, author: str = _ROLE) -> dict[str, Any]:
    return {"msg_id": msg_id, "author": author, "content": content}


def _ready(fakes: _Fakes, *, recorded: str | None = "msg-10") -> Conductor:
    conductor, sessions = _setup()
    fakes.install(conductor)
    asyncio.run(conductor._end_board_sessions(sessions))
    conductor._record_held_claim_kinds()
    conductor._last_role_post_id = recorded
    return conductor


def _notice_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(_NOTICE_LOGS)]


def test_no_held_claim_reads_nothing(caplog: pytest.LogCaptureFixture) -> None:
    # Through ``run()``: the early return sits before the read.
    conductor, _ = _setup()
    conductor._held_claims = {}
    conductor._held_identities = {}
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")])
    fakes.install(conductor)
    conductor._last_role_post_id = "msg-10"

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        return "outcome"

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        outcome: Any = asyncio.run(conductor.run())
    assert outcome == "outcome"
    assert fakes.reads == 0
    assert fakes.posts == []
    assert _notice_logs(caplog) == []


async def _noop() -> None:
    return None


@pytest.mark.parametrize(
    "handoff", ["NEXT: Bohr", "NEXT: pr-review SpirrowGames/spirrow-mindwire#1"]
)
def test_latest_role_post_hands_on_posts_notice(
    handoff: str, caplog: pytest.LogCaptureFixture
) -> None:
    fakes = _Fakes([_msg("msg-9", "x", "Bohr"), _msg("msg-10", f"done\n{handoff}")])
    conductor = _ready(fakes)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_held_claims())
    assert fakes.reads == 1
    assert len(fakes.posts) == 1
    body = fakes.posts[0]
    assert body.rstrip().endswith("NEXT: human")
    assert f"`{handoff}`" in body
    assert not any(line.startswith("NEXT: Bohr") for line in body.splitlines())
    assert _notice_logs(caplog) == []


def test_read_failure_logs_and_posts_nothing(caplog: pytest.LogCaptureFixture) -> None:
    fakes = _Fakes(None)
    conductor = _ready(fakes)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_held_claims())
    assert fakes.reads == 1
    assert fakes.posts == []
    logs = _notice_logs(caplog)
    assert len(logs) == 2  # the read failure, then the one ID-free notice line
    assert logs[1].startswith(_COUNTS + " thread=")
    assert "rid-" not in " ".join(logs)


def test_later_post_same_author_logs_and_posts_nothing(caplog: pytest.LogCaptureFixture) -> None:
    # The recorded reply is msg-10; a later post under the same author (msg-11) is newest. The
    # ids differ, so the route stays as it is and only the log line is written (msg-14960 adv. 3).
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr"), _msg("msg-11", "more\nNEXT: Bohr")])
    conductor = _ready(fakes)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_held_claims())
    assert fakes.posts == []
    logs = _notice_logs(caplog)
    assert len(logs) == 1
    assert logs[0] == _COUNTS + " thread=" + conductor._thread_ref.thread_id


def test_incomplete_kinds_logs_once_and_posts_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")])
    conductor, sessions = _setup()
    fakes.install(conductor)

    def _kind_boom(**kw: Any) -> NoticeKind:
        raise ValueError("B")

    monkeypatch.setattr(core_mod, "held_notice_kind", _kind_boom)
    asyncio.run(conductor._end_board_sessions(sessions))
    conductor._record_held_claim_kinds()
    conductor._last_role_post_id = "msg-10"
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_held_claims())
    assert fakes.posts == []
    logs = _notice_logs(caplog)
    assert logs == [
        "identity_claim.held_at_run_end kinds_incomplete held=4 kinds=0 thread="
        + conductor._thread_ref.thread_id
    ]


def test_resolved_thread_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    # ``_post_as_conductor_relay`` turns a resolved thread into an empty msg_id.
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")], posted_id="")
    conductor = _ready(fakes)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_held_claims())
    assert len(fakes.posts) == 1
    logs = _notice_logs(caplog)
    assert len(logs) == 1
    assert logs[0] == _COUNTS + " thread=" + conductor._thread_ref.thread_id + " post_refused"
    assert "rid-" not in logs[0]


def test_post_failure_logs_once_and_keeps_outcome(caplog: pytest.LogCaptureFixture) -> None:
    # The relay raises: the dedicated fallback writes the counts line once, with no claim id and
    # no exception text, and the run's outcome is kept (PR #783 gate round 1 Obj 1).
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")])
    fakes.post_exc = TimeoutError("secret-detail rid-A")
    conductor, handles = _setup()
    fakes.install(conductor)

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        conductor._last_role_post_id = "msg-10"  # as a round records the role's reply
        return "outcome"

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        outcome: Any = asyncio.run(conductor.run())
    assert outcome == "outcome"
    assert len(fakes.posts) == 1
    logs = _notice_logs(caplog)
    assert logs == [
        _COUNTS + " thread=" + conductor._thread_ref.thread_id + " post_failed=TimeoutError"
    ]
    # caplog.text is the formatted output, traceback included, so an exc_info=True
    # added to the warning would also be caught here (getMessage() omits it).
    joined = caplog.text
    assert "rid-" not in joined
    assert "secret-detail" not in joined


def test_notice_failure_does_not_replace_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")])
    conductor, handles = _setup()
    fakes.install(conductor)
    conductor._last_role_post_id = "msg-10"

    def _plan_boom(**kw: Any) -> Any:
        raise RuntimeError("C")

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        return "outcome"

    monkeypatch.setattr(core_mod, "plan_held_claims_notice", _plan_boom)
    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG):
        outcome: Any = asyncio.run(conductor.run())
    assert outcome == "outcome"
    assert fakes.posts == []
    assert [m for m in _notice_logs(caplog) if m.startswith("identity_claim.notice_failed")]


def test_raised_end_post_failure_keeps_original_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # T48 A2b-2b-2: the rounds raise A, the notice's post raises B; the caller gets A itself.
    fakes = _Fakes([_msg("msg-10", "done\nNEXT: Bohr")])
    fakes.post_exc = TimeoutError("secret-detail rid-A")
    conductor, handles = _setup()
    fakes.install(conductor)
    original_exc = RuntimeError("rounds failed")

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        conductor._last_role_post_id = "msg-10"
        raise original_exc

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as exc_info:
        asyncio.run(conductor.run())
    assert exc_info.value is original_exc
    assert fakes.reads == 1
    # The fake records the attempt before raising: exactly one post was tried, and the operator
    # got exactly the one fallback line (PR #792 gate round 1 Obj 1).
    assert len(fakes.posts) == 1
    assert _notice_logs(caplog) == [
        _COUNTS + " thread=" + conductor._thread_ref.thread_id + " post_failed=TimeoutError"
    ]
    joined = caplog.text
    assert "rid-" not in joined
    assert "secret-detail" not in joined


@pytest.mark.parametrize(
    "notice_exc", [KeyError("rid-A"), asyncio.CancelledError("rid-A")], ids=["error", "cancel"]
)
def test_raised_end_notice_raising_keeps_original_exception(
    notice_exc: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    # Even a notice step that raises past its own handler does not replace A, and that holds for
    # a cancel arriving during the notice too (BaseException handler; PR #792 gate round 1 Obj 2).
    conductor, handles = _setup()
    original_exc = RuntimeError("rounds failed")

    async def _notice_boom() -> None:
        raise notice_exc

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        raise original_exc

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._notify_held_claims = _notice_boom  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as exc_info:
        asyncio.run(conductor.run())
    assert exc_info.value is original_exc
    assert _notice_logs(caplog) == [
        f"identity_claim.notice_failed thread={conductor._thread_ref.thread_id}"
        f" ({type(notice_exc).__name__})"
    ]
    assert "rid-A" not in caplog.text


@pytest.mark.parametrize("end", ["normal", "raised", "cancelled"])
def test_notice_called_once_per_run(end: str) -> None:
    # Counts the calls of _notify_held_claims itself, so an early return on an empty claim set
    # cannot hide a second call (Einstein advisory on A2b-2b-2).
    conductor, handles = _setup()
    calls: list[int] = []

    async def _count() -> None:
        calls.append(1)

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        if end == "raised":
            raise RuntimeError("A")
        if end == "cancelled":
            raise asyncio.CancelledError()
        return "outcome"

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    conductor._notify_held_claims = _count  # type: ignore[method-assign]
    if end == "normal":
        outcome: Any = asyncio.run(conductor.run())
        assert outcome == "outcome"
    else:
        expected: type[BaseException] = RuntimeError if end == "raised" else asyncio.CancelledError
        with pytest.raises(expected):
            asyncio.run(conductor.run())
    assert len(calls) == (0 if end == "cancelled" else 1)
