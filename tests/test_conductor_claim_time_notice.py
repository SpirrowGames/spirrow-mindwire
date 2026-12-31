"""Claim-time notice: an identity claim answered ``refused`` or ``unknown`` (T48 A3).

Bohr msg-15467 / msg-15470 / msg-15472 and Einstein's go on msg-15472. Each run goes through the
conductor with an injected :class:`IdentityClaimGate`; a second ``run()`` on the same chatroom
is the next tick.

| test | case |
|---|---|
| test_refused_notice_shows_requesting_side_and_no_ids | refused: one post, its body (test 7, 28) |
| test_unknown_notice_says_claim_may_be_ours | lost answer: one post, its body (28) |
| test_posted_notice_stops_the_retry | posted: next tick takes no claim, posts nothing |
| test_stale_head_logs_and_posts_nothing | anchor no longer newest: log line, no post |
| test_post_failure_retries_next_tick | post not accepted, head unchanged: next tick retries |
| test_executor_not_selected_after_claim_is_not_not_started | spawn once, never "not started" |
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

import pytest
from test_conductor_session_board_wiring import (
    _REPLIES,
    _ROSTER,
    _Chatroom,
    _ClaimMcp,
    _Dispatcher,
    _human_to_implementer,
    _OpenClaimGuard,
    _thread_ref,
)

from spirrow_mindwire.conductor.core import Conductor, SpawnClaimRefused, StopReason
from spirrow_mindwire.executor_pool.local_gate import ExecutorNotSelectedError
from spirrow_mindwire.identity.claim_gate import (
    RECOVER_LIST_COMMAND,
    ClaimDecision,
    IdentityClaimGate,
    IdentityClaimStore,
    NoticeKind,
)

# Hidden values: the request id and the claim id never reach a post or a log line.
_RID = "rid-SENTINEL-7f3a"
_CLAIM_ID = "claim-SENTINEL-91c2"
_LOG_PREFIX = "identity_claim.not_taken"


class _Unknown:
    """A Magickit call that raises: the answer is lost (``unknown``)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append(name)
        raise TimeoutError(f"secret-detail {_RID} {_CLAIM_ID}")


def _gate(tmp_path: Any, call: Any) -> IdentityClaimGate:
    store = IdentityClaimStore(tmp_path, guard=_OpenClaimGuard(), sync_dir=lambda p: None)
    return IdentityClaimGate(enabled=True, store=store, call_tool=call, new_request_id=lambda: _RID)


def _conductor(chat: _Chatroom, disp: Any, gate: Any) -> Conductor:
    return Conductor(
        mcp=chat,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        identity_claim_gate=gate,
    )


def _tick(chat: _Chatroom, gate: Any) -> tuple[Any, _Dispatcher]:
    disp = _Dispatcher(chat, _REPLIES)
    return asyncio.run(_conductor(chat, disp, gate).run()), disp


def _logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(_LOG_PREFIX)]


def _assert_shown(body: str) -> None:
    ref = _thread_ref()
    assert "取得を試みた側:" in body
    assert f"project={ref.project_id}" in body
    assert "identity=heisenberg" in body
    assert f"thread={ref.thread_id}" in body
    assert "executor=local" in body
    assert RECOVER_LIST_COMMAND in body
    assert body.rstrip().splitlines()[-3:] == [
        body.rstrip().splitlines()[-3],
        "TIER-C-CHECK: none",
        "NEXT: human",
    ]
    assert body.rstrip().splitlines()[-3].startswith("HUMAN-TASK: ")


def _assert_hidden(text: str) -> None:
    assert _RID not in text
    assert _CLAIM_ID not in text
    assert "secret-detail" not in text


def test_refused_notice_shows_requesting_side_and_no_ids(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    chat = _human_to_implementer()
    mk = _ClaimMcp({"state": "refused", "claim_id": _CLAIM_ID})
    with caplog.at_level(logging.DEBUG):
        outcome, disp = _tick(chat, _gate(tmp_path, mk))
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert disp.spawns == []
    assert len(chat.posts) == 1
    body = chat.posts[0]["content"]
    assert "(拒否)" in body
    _assert_shown(body)
    _assert_hidden(body)
    assert _logs(caplog) == []
    _assert_hidden(caplog.text)


def test_unknown_notice_says_claim_may_be_ours(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    chat = _human_to_implementer()
    with caplog.at_level(logging.DEBUG):
        outcome, disp = _tick(chat, _gate(tmp_path, _Unknown()))
    assert outcome.stop_reason is StopReason.CLAIM_REFUSED
    assert disp.spawns == []
    assert len(chat.posts) == 1
    body = chat.posts[0]["content"]
    assert "(取得結果不明)" in body
    assert "こちらがすでに claim を取っている可能性もあります" in body
    assert "自動では取り直さない" in body
    assert "conductor が落ちた場合はこの通知も出ず" in body
    _assert_shown(body)
    _assert_hidden(body)
    _assert_hidden(caplog.text)


def test_posted_notice_stops_the_retry(tmp_path: Any) -> None:
    # CLAIM_REFUSED itself stays non-terminal (tests/test_claim_refused_stop.py::
    # test_claim_refused_is_not_terminal); the retry stops because the posted notice is the new
    # head and hands to ``human``, so the next tick never reaches ``_spawn``.
    chat = _human_to_implementer()
    mk = _ClaimMcp({"state": "refused"})
    gate = _gate(tmp_path, mk)
    _tick(chat, gate)
    assert mk.calls == ["identity_claim"]
    assert len(chat.posts) == 1
    _tick(chat, gate)
    assert mk.calls == ["identity_claim"]
    assert len(chat.posts) == 1


def test_stale_head_logs_and_posts_nothing(tmp_path: Any, caplog: pytest.LogCaptureFixture) -> None:
    # The anchor handoff is no longer the newest message (here: a notice was posted after it),
    # so calling the notice again from that old post gives the log line only.
    chat = _human_to_implementer()
    anchor = chat.messages[-1]
    chat.add("conductor-relay", "notice\nNEXT: human")
    conductor = _conductor(chat, _Dispatcher(chat, _REPLIES), None)
    refused = SpawnClaimRefused(claim=None, identity_decision=ClaimDecision("refused", None))
    with caplog.at_level(logging.DEBUG):
        asyncio.run(conductor._notify_claim_not_taken(refused, anchor))
    assert chat.posts == []
    assert _logs(caplog) == [f"{_LOG_PREFIX} verdict=refused thread={_thread_ref().thread_id}"]


def test_post_failure_retries_next_tick(
    tmp_path: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fake refuses the post before accepting it: nothing is added and the head is unchanged,
    # so the next tick observes the same handoff and takes the claim again (Einstein's advisory
    # on msg-15472: the retry follows the observed head, not the exception).
    chat = _human_to_implementer()
    attempts: list[str] = []
    real = chat.call_tool

    async def _call(name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_post_message":
            attempts.append(arguments["content"])
            raise TimeoutError(f"secret-detail {_RID}")
        return await real(name, arguments)

    monkeypatch.setattr(chat, "call_tool", _call)
    mk = _ClaimMcp({"state": "refused"})
    gate = _gate(tmp_path, mk)
    with caplog.at_level(logging.DEBUG):
        _tick(chat, gate)
    assert len(attempts) == 1
    assert chat.posts == []
    thread = _thread_ref().thread_id
    assert _logs(caplog) == [
        f"{_LOG_PREFIX} verdict=refused thread={thread} post_failed=TimeoutError"
    ]
    _assert_hidden(caplog.text)
    _tick(chat, gate)
    assert mk.calls == ["identity_claim", "identity_claim"]
    assert len(attempts) == 2


def test_executor_not_selected_after_claim_is_not_not_started(tmp_path: Any) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    mk = _ClaimMcp({"state": "active", "claim_id": _CLAIM_ID})
    conductor = _conductor(chat, disp, _gate(tmp_path, mk))

    async def _dispatch(handle: Any, event: Any) -> None:
        raise ExecutorNotSelectedError(cast(Any, object()))

    disp.dispatch = _dispatch  # type: ignore[method-assign]
    with pytest.raises(ExecutorNotSelectedError):
        asyncio.run(conductor.run())
    assert len(disp.spawns) == 1
    assert mk.calls == ["identity_claim"]
    assert set(conductor._held_claim_kinds) == {_RID}
    assert conductor._held_claim_kinds[_RID] is not NoticeKind.NOT_STARTED
