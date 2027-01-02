"""The real Magickit adapters of the remote turn (ADR-2026-10-09-23 unit 4c, design v6).

:class:`HttpTurnRequestClient` runs on an ``httpx.MockTransport`` that answers as
spirrow-magickit's ``executor_pool/api.py`` at ``1a7684a`` does; :class:`MagickitRemotePoster`
runs on a fake MCP caller that answers as ``chatroom_post_message`` with ``idempotency_key``
(Magickit #175) does.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from spirrow_mindwire.executor_pool.remote import (
    TurnRequestConflictError,
    TurnRequestUnreachableError,
    completed_with_claim_token,
)
from spirrow_mindwire.executor_pool.remote_magickit import (
    IDEMPOTENCY_KEY_REUSED,
    HttpTurnRequestClient,
    MagickitRemotePoster,
    TurnRequestProtocolError,
)
from spirrow_mindwire.magickit.client import MagickitMcpError, ThreadResolvedError
from spirrow_mindwire.value_objects import Role

BASE = "http://magickit.test:8000"
ROW: dict[str, Any] = {
    "id": "r1",
    "project": "spirrow-playproof",
    "thread_id": "T-x",
    "executor": "sg-proof-dev-01",
    "tag": "executor/v1",
    "payload": {},
    "state": "queued",
    "status": "pending",
    "result": None,
    "reject_reason": None,
}


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> HttpTurnRequestClient:
    transport = httpx.MockTransport(handler)
    return HttpTurnRequestClient(BASE, client=httpx.AsyncClient(transport=transport))


class _Seen:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []


def _answer(
    seen: _Seen, status: int, body: Any = None
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.requests.append(request)
        return httpx.Response(status, json=body)

    return handler


# --- HttpTurnRequestClient ---------------------------------------------------------------------


@pytest.mark.parametrize("code", [201, 200])
def test_create_sends_caller_id_and_reads_row_written_or_replayed(code: int) -> None:
    seen = _Seen()
    client = _client(_answer(seen, code, {**ROW, "created": code == 201}))
    row = _run(
        client.create(
            request_id="r1",
            project="spirrow-playproof",
            thread_id="T-x",
            executor="sg-proof-dev-01",
            tag="executor/v1",
            payload={"k": 1},
        )
    )
    assert (row.request_id, row.status) == ("r1", "pending")
    (req,) = seen.requests
    assert req.method == "POST"
    assert req.url.path == "/v1/executor-pool/turn-requests"
    assert json.loads(req.content) == {
        "id": "r1",
        "project": "spirrow-playproof",
        "thread_id": "T-x",
        "executor": "sg-proof-dev-01",
        "tag": "executor/v1",
        "payload": {"k": 1},
    }


@pytest.mark.parametrize("error", ["executor_reserved", "thread_occupied", "request_id_mismatch"])
def test_create_409_is_a_named_conflict(error: str) -> None:
    client = _client(_answer(_Seen(), 409, {"error": error}))
    with pytest.raises(TurnRequestConflictError) as info:
        _run(
            client.create(
                request_id="r1",
                project="p",
                thread_id="t",
                executor="e",
                tag="g",
                payload={},
            )
        )
    assert info.value.error == error


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("withdrawn", "withdrawn"),
        ("withdrawn", "rejected"),
        ("claimed", "claimed"),
        ("completed", "completed"),
        ("completed", "acked"),
        ("completed", "lost"),
    ],
)
def test_withdrawal_is_a_put_with_the_target_and_reads_the_outcome(
    outcome: str, status: str
) -> None:
    seen = _Seen()
    answer = {"outcome": outcome, "turn_request": {**ROW, "status": status}}
    client = _client(_answer(seen, 200, answer))
    got, row = _run(client.withdraw(request_id="r1", project="p", thread_id="t", executor="e"))
    assert got == outcome
    assert (row.request_id, row.status) == ("r1", status)
    (req,) = seen.requests
    assert (req.method, req.url.path) == ("PUT", "/v1/executor-pool/turn-requests/r1/withdrawal")
    assert json.loads(req.content) == {"project": "p", "thread_id": "t", "executor": "e"}


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("withdrawn", "claimed"),
        ("withdrawn", "pending"),
        ("withdrawn", "completed"),
        ("claimed", "withdrawn"),
        ("claimed", "completed"),
        ("completed", "pending"),
        ("completed", "claimed"),
    ],
)
def test_contradictory_withdrawal_is_a_protocol_error(outcome: str, status: str) -> None:
    """PR #716 finding 2."""
    answer = {"outcome": outcome, "turn_request": {**ROW, "status": status}}
    client = _client(_answer(_Seen(), 200, answer))
    with pytest.raises(TurnRequestProtocolError):
        _run(client.withdraw(request_id="r1", project="p", thread_id="t", executor="e"))


def test_withdrawal_unknown_outcome_is_a_protocol_error() -> None:
    client = _client(_answer(_Seen(), 200, {"outcome": "pending", "turn_request": ROW}))
    with pytest.raises(TurnRequestProtocolError):
        _run(client.withdraw(request_id="r1", project="p", thread_id="t", executor="e"))


def test_status_reads_result_and_404_is_none() -> None:
    done = {**ROW, "state": "done", "status": "completed", "result": {"ok": True, "body": "b"}}
    seen = _Seen()
    row = _run(_client(_answer(seen, 200, done)).status("r1"))
    assert row is not None
    assert row.status == "completed"
    assert row.result == {"ok": True, "body": "b"}
    assert (seen.requests[0].method, seen.requests[0].url.path) == (
        "GET",
        "/v1/executor-pool/turn-requests/r1",
    )
    assert _run(_client(_answer(_Seen(), 404, {"error": "not_found"})).status("r1")) is None


_MISSING = object()


@pytest.mark.parametrize(
    ("state", "auth", "expected"),
    [
        ("done", "token", True),
        ("done", None, False),
        ("done", _MISSING, False),
        ("done", True, False),
        ("done", "TOKEN", False),
        ("done", "token ", False),
        ("done", "", False),
        ("done", 1, False),
        ("claimed", "token", False),
        ("queued", "token", False),
        (_MISSING, "token", False),
        (["done"], "token", False),
    ],
)
def test_completed_with_claim_token_is_strict(state: Any, auth: Any, expected: bool) -> None:
    """msg-13354 §1: only ``state == "done"`` with ``completion_auth`` the str ``"token"``
    grounds an automatic recovery; every other value of the listed set does not."""
    body = {**ROW, "status": "completed", "result": {"ok": True, "body": "b"}}
    del body["state"]
    if state is not _MISSING:
        body["state"] = state
    if auth is not _MISSING:
        body["completion_auth"] = auth
    row = _run(_client(_answer(_Seen(), 200, body)).status("r1"))
    assert row is not None
    assert completed_with_claim_token(row) is expected


def test_ack_row_404_none_and_409_conflict() -> None:
    acked = {**ROW, "state": "done", "status": "acked"}
    row = _run(_client(_answer(_Seen(), 200, acked)).ack("r1"))
    assert row is not None and row.status == "acked"
    assert _run(_client(_answer(_Seen(), 404, {"error": "not_found"})).ack("r1")) is None
    with pytest.raises(TurnRequestConflictError) as info:
        _run(_client(_answer(_Seen(), 409, {"error": "not_completed"})).ack("r1"))
    assert info.value.error == "not_completed"


def test_mark_lost_true_on_200_false_on_409() -> None:
    seen = _Seen()
    assert _run(_client(_answer(seen, 200, {"transitioned": True})).mark_lost("r1")) is True
    assert seen.requests[0].url.path == "/v1/executor-pool/turn-requests/r1/lost"
    assert _run(_client(_answer(_Seen(), 409, {"transitioned": False})).mark_lost("r1")) is False


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (200, {"transitioned": False}),
        (200, {}),
        (200, {"transitioned": "true"}),
        (200, {"transitioned": 1}),
        (200, ["transitioned"]),
        (409, {"transitioned": True}),
        (409, {"error": "not_claimed"}),
    ],
)
def test_contradictory_lost_answer_is_a_protocol_error(code: int, body: Any) -> None:
    """PR #718 finding 3: ``transitioned`` must be a bool agreeing with the code."""
    with pytest.raises(TurnRequestProtocolError):
        _run(_client(_answer(_Seen(), code, body)).mark_lost("r1"))


def _row_call(call: str, row: dict[str, Any]) -> Any:
    """The coroutine of one row-returning call answered with ``row``."""
    if call == "withdraw":
        client = _client(_answer(_Seen(), 200, {"outcome": "completed", "turn_request": row}))
        return client.withdraw(request_id="r1", project="p", thread_id="t", executor="e")
    if call == "create":
        return _client(_answer(_Seen(), 201, row)).create(
            request_id="r1", project="p", thread_id="t", executor="e", tag="g", payload={}
        )
    return getattr(_client(_answer(_Seen(), 200, row)), call)("r1")


@pytest.mark.parametrize("call", ["create", "withdraw", "status", "ack"])
@pytest.mark.parametrize("status", ["queued", "done", "PENDING", ""])
def test_unknown_row_status_is_a_protocol_error(call: str, status: str) -> None:
    """PR #718 finding 2."""
    with pytest.raises(TurnRequestProtocolError):
        _run(_row_call(call, {**ROW, "status": status}))


def test_every_documented_row_status_is_read() -> None:
    for status in ("pending", "claimed", "completed", "acked", "rejected", "withdrawn", "lost"):
        row = _run(_client(_answer(_Seen(), 200, {**ROW, "status": status})).status("r1"))
        assert row is not None and row.status == status


def test_transport_error_and_5xx_are_unreachable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TurnRequestUnreachableError):
        _run(_client(boom).status("r1"))
    with pytest.raises(TurnRequestUnreachableError):
        _run(_client(_answer(_Seen(), 503, {"detail": "down"})).status("r1"))


@pytest.mark.parametrize(
    ("code", "body"),
    [(422, {"detail": "bad"}), (200, {"status": "pending"}), (409, {"transitioned": False})],
)
def test_contract_breaks_are_protocol_errors_not_retried(code: int, body: Any) -> None:
    with pytest.raises(TurnRequestProtocolError):
        _run(_client(_answer(_Seen(), code, body)).ack("r1"))


OTHER = {**ROW, "id": "r2"}


@pytest.mark.parametrize("call", ["create", "withdraw", "status", "ack"])
def test_row_for_another_request_is_a_protocol_error(call: str) -> None:
    """Einstein PR #702 finding 7: every row-returning call checks the row's id."""
    row = {**OTHER, "status": "completed"} if call == "withdraw" else OTHER
    with pytest.raises(TurnRequestProtocolError):
        _run(_row_call(call, row))


def test_empty_base_url_is_refused() -> None:
    with pytest.raises(ValueError):
        HttpTurnRequestClient("")


# --- MagickitRemotePoster ----------------------------------------------------------------------


class FakeMcp:
    """``chatroom_post_message`` with #175's key: first write stores, a same-argument retry is
    answered from the store without a body, different arguments are ``IdempotencyKeyReused``."""

    def __init__(self, refuse_disposition: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.stored: dict[str, tuple[dict[str, Any], str]] = {}
        self.refuse_disposition = refuse_disposition
        self.resolved = False

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == "chatroom_post_message"
        self.calls.append(arguments)
        if self.resolved:
            raise ThreadResolvedError("resolved", error_type="ThreadResolvedError")
        if "disposition" in arguments and self.refuse_disposition:
            raise MagickitMcpError("refused", error_type=self.refuse_disposition)
        key = arguments["idempotency_key"]
        request = {k: v for k, v in arguments.items() if k != "idempotency_key"}
        if key in self.stored:
            first, msg_id = self.stored[key]
            if first != request:
                raise MagickitMcpError("reused", error_type=IDEMPOTENCY_KEY_REUSED)
            return {
                "msg": {
                    "msg_id": msg_id,
                    "thread_id": arguments["thread_id"],
                    "author": arguments["author"],
                    "closes_thread": None,
                },
                "thread_status_changed_to": None,
                "replayed": True,
            }
        msg_id = f"msg-{len(self.stored) + 1}"
        self.stored[key] = (request, msg_id)
        return {"msg": {"msg_id": msg_id, "content": arguments["content"]}}


ROSTER = {"Bohr": Role.PROPOSER, "Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
BODY = "did the work\n\nNEXT: Bohr"
STOP_BODY = "all done\n\nSTOP: done"


def _post(
    poster: MagickitRemotePoster, body: str = BODY, options: dict[str, Any] | None = None
) -> Any:
    return _run(
        poster.post(
            project="spirrow-playproof",
            thread_id="T-x",
            author="Heisenberg",
            role="implementer",
            body=body,
            reply_to="msg-9",
            idempotency_key="remote:r1",
            options=dict(poster.post_options(body=body)) if options is None else options,
        )
    )


def test_poster_sends_the_key_and_reply_fields() -> None:
    mcp = FakeMcp()
    answer = _post(MagickitRemotePoster(mcp, roster=ROSTER))
    assert (answer.msg_id, answer.replayed) == ("msg-1", False)
    (call,) = mcp.calls
    assert call == {
        "project": "spirrow-playproof",
        "thread_id": "T-x",
        "msg_type": "report",
        "author": "Heisenberg",
        "content": BODY,
        "reply_to": "msg-9",
        "idempotency_key": "remote:r1",
        "role": "implementer",
    }


@pytest.mark.parametrize("body", [BODY, STOP_BODY])
def test_poster_arguments_are_identical_on_retry(body: str) -> None:
    mcp = FakeMcp()
    first = _post(MagickitRemotePoster(mcp, roster=ROSTER), body)
    # A restart: a new poster, the same inputs.
    again = _post(MagickitRemotePoster(mcp, roster=ROSTER), body)
    assert mcp.calls[0] == mcp.calls[1]
    assert (again.msg_id, again.replayed) == (first.msg_id, True)
    assert len(mcp.stored) == 1
    if body is STOP_BODY:
        assert mcp.calls[0]["disposition"] == {"kind": "done"}


def test_refused_disposition_is_sent_again_without_it() -> None:
    mcp = FakeMcp(refuse_disposition="DispositionValidationUnavailableError")
    answer = _post(MagickitRemotePoster(mcp, roster=ROSTER), STOP_BODY)
    assert answer.msg_id == "msg-1"
    assert ["disposition" in c for c in mcp.calls] == [True, False]


def test_key_reused_retries_without_disposition() -> None:
    # First attempt: the registry was down, so the post was stored without the disposition.
    mcp = FakeMcp(refuse_disposition="DispositionValidationUnavailableError")
    first = _post(MagickitRemotePoster(mcp, roster=ROSTER), STOP_BODY)
    # After a restart the registry answers: the full form is refused as a reused key, and the
    # form without the field reaches the stored post.
    mcp.refuse_disposition = None
    again = _post(MagickitRemotePoster(mcp, roster=ROSTER), STOP_BODY)
    assert (again.msg_id, again.replayed) == (first.msg_id, True)
    assert len(mcp.stored) == 1


def test_other_refusals_and_resolved_thread_propagate() -> None:
    mcp = FakeMcp(refuse_disposition="RoleNotAllowed")
    with pytest.raises(MagickitMcpError):
        _post(MagickitRemotePoster(mcp, roster=ROSTER), STOP_BODY)
    assert len(mcp.calls) == 1
    gone = FakeMcp()
    gone.resolved = True
    with pytest.raises(ThreadResolvedError):
        _post(MagickitRemotePoster(gone, roster=ROSTER))


def test_post_options_are_json_and_carry_the_disposition() -> None:
    poster = MagickitRemotePoster(FakeMcp(), roster=ROSTER)
    assert poster.post_options(body=BODY) == {"msg_type": "report", "disposition": None}
    opts = poster.post_options(body=STOP_BODY)
    assert opts == {"msg_type": "report", "disposition": {"kind": "done"}}
    assert json.loads(json.dumps(opts)) == opts
    bare = MagickitRemotePoster(FakeMcp(), reply_msg_type="comment")
    assert bare.post_options(body=STOP_BODY) == {"msg_type": "comment", "disposition": None}


def test_saved_options_survive_a_restart_with_another_configuration() -> None:
    """Einstein PR #702 finding 8: the first post carried a disposition; after a restart with
    no roster and another reply type, the saved options reach the stored post."""
    mcp = FakeMcp()
    first_poster = MagickitRemotePoster(mcp, roster=ROSTER)
    saved = dict(first_poster.post_options(body=STOP_BODY))
    first = _post(first_poster, STOP_BODY, saved)
    restarted = MagickitRemotePoster(mcp, reply_msg_type="comment", roster=None)
    again = _post(restarted, STOP_BODY, saved)
    assert (again.msg_id, again.replayed) == (first.msg_id, True)
    assert mcp.calls[0] == mcp.calls[1]
    assert len(mcp.stored) == 1


def test_options_without_msg_type_are_refused() -> None:
    with pytest.raises(ValueError):
        _post(MagickitRemotePoster(FakeMcp()), BODY, {"disposition": None})


def test_answer_without_msg_id_is_an_error() -> None:
    class Empty:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            return {"msg": {}}

    with pytest.raises(MagickitMcpError):
        _post(MagickitRemotePoster(Empty()))
