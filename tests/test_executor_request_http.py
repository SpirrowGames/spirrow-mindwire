"""DRAFT tests for request_http (4c-3a unit 1)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from spirrow_mindwire.executor_pool.executor_port import TurnResult
from spirrow_mindwire.executor_pool.request_http import HttpRequestPort, RequestPortError

TOKEN = "tok-SECRET-123"


def _port(handler: Callable[[httpx.Request], httpx.Response]) -> HttpRequestPort:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HttpRequestPort("http://mk", instance_id="i-1", identity="Heisenberg", client=client)


def test_claim_sends_capability_and_returns_token() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200, json={"transitioned": True, "turn_request": {}, "claim_token": TOKEN}
        )

    grant = _port(handler).claim("r1", "sg-proof-dev-01")
    assert seen["url"].endswith("/v1/executor-pool/turn-requests/r1/claim")
    assert seen["body"] == {
        "executor": "sg-proof-dev-01",
        "instance_id": "i-1",
        "identity": "Heisenberg",
        "claim_token_capable": True,
    }
    assert grant is not None and grant.claim_token == TOKEN


@pytest.mark.parametrize("status", [409, 422])
def test_refused_complete_and_heartbeat_are_sent_once(status: int) -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(
            status, json={"detail": [{"type": "missing", "field": "claim_token"}]}
        )

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is False
    assert (
        port.complete(TurnResult(request_id="r1", ok=True, body="b"), TOKEN, executor="e1") is False
    )
    assert len(calls) == 2


def test_422_log_carries_type_and_field_only(caplog: pytest.LogCaptureFixture) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"type": "string_type", "field": None, "input": "LEAK"}], "x": "LEAK"},
        )

    with caplog.at_level(logging.WARNING):
        assert _port(handler).heartbeat("r1", "e1", TOKEN) is False
    assert "string_type" in caplog.text
    assert "LEAK" not in caplog.text
    assert TOKEN not in caplog.text


def test_bad_request_id_never_reaches_the_client() -> None:
    def handler(req: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("sent")

    with pytest.raises(RequestPortError):
        _port(handler).claim("a/../b", "e1")


def test_trailing_newline_request_id_never_reaches_the_client() -> None:
    """Obj-r1-2: ``$`` would accept ``r1\\n``; fullmatch does not."""

    def handler(req: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("sent")

    with pytest.raises(RequestPortError):
        _port(handler).heartbeat("r1\n", "e1", TOKEN)


def test_422_log_replaces_unknown_values(caplog: pytest.LogCaptureFixture) -> None:
    """Obj-r1-3: type / field strings outside the fixed sets never reach the log."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": [{"type": TOKEN, "field": TOKEN}]})

    with caplog.at_level(logging.WARNING):
        assert _port(handler).heartbeat("r1", "e1", TOKEN) is False
    assert TOKEN not in caplog.text
    assert "other" in caplog.text


@pytest.mark.parametrize(
    "entry",
    [
        {"type": ["missing"], "field": "claim_token"},
        {"type": {"k": "missing"}, "field": "claim_token"},
        {"type": "missing", "field": ["claim_token"]},
        {"type": "missing", "field": {"k": "claim_token"}},
    ],
)
def test_422_with_unhashable_values_is_still_a_refusal(entry: dict[str, Any]) -> None:
    """Obj-r2-1: arrays / objects in type or field never turn a 422 into an exception."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": [entry]})

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is False
    assert (
        port.complete(TurnResult(request_id="r1", ok=True, body="b"), TOKEN, executor="e1") is False
    )


@pytest.mark.parametrize(
    "content",
    [b"[" * 2000 + b"]" * 2000, b"not json"],
    ids=["deeply-nested", "not-json"],
)
def test_422_with_unparseable_body_is_still_a_refusal(content: bytes) -> None:
    """Obj-r3-1: a body the JSON decoder cannot read (RecursionError included) is a refusal."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, content=content)

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is False
    assert (
        port.complete(TurnResult(request_id="r1", ok=True, body="b"), TOKEN, executor="e1") is False
    )


@pytest.mark.parametrize("exc", [RecursionError, ValueError])
def test_422_whose_decoder_raises_is_still_a_refusal(
    monkeypatch: pytest.MonkeyPatch, exc: type[Exception]
) -> None:
    """Round-4 advisory: the decoder raising is a refusal, whatever the recursion limit."""

    def raising_json(self: httpx.Response, **kwargs: Any) -> Any:
        raise exc("decoder stub")

    monkeypatch.setattr(httpx.Response, "json", raising_json)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, content=b"{}")

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is False
    assert (
        port.complete(TurnResult(request_id="r1", ok=True, body="b"), TOKEN, executor="e1") is False
    )


def _row(**payload: Any) -> dict[str, Any]:
    base = {"role": "implementer", "handoff_msg_id": "msg-1"}
    base.update(payload)
    return {"id": "r1", "project": "p", "thread_id": "T-x", "tag": "executor/v1", "payload": base}


def test_next_request_query_and_empty_queue() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["path"] = req.url.path
        seen["params"] = dict(req.url.params)
        return httpx.Response(200, json={"turn_requests": []})

    assert _port(handler).next_request("e1") is None
    assert seen == {
        "method": "GET",
        "path": "/v1/executor-pool/turn-requests",
        "params": {"executor": "e1", "state": "pending", "limit": "1"},
    }


def test_next_request_decodes_a_row_with_continuation_fields() -> None:
    row = _row(
        branch="feature/x", branch_overridden=True, stranded_sha="abc", stranded_on="s1", extra=1
    )

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"turn_requests": [row]})

    req = _port(handler).next_request("e1")
    assert req is not None
    assert (req.request_id, req.project, req.thread_id, req.tag) == (
        "r1",
        "p",
        "T-x",
        "executor/v1",
    )
    assert (req.role, req.handoff_msg_id) == ("implementer", "msg-1")
    assert (req.branch, req.branch_overridden) == ("feature/x", True)
    assert (req.stranded_sha, req.stranded_on) == ("abc", "s1")
    assert req.payload["extra"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"turn_requests": None},
        {"turn_requests": False},
        {"turn_requests": {"a": 1}},
        {"turn_requests": ["x"]},
        {"turn_requests": [{**_row(), "payload": None}]},
        {"turn_requests": [{**_row(), "id": ""}]},
        {"turn_requests": [_row(branch_overridden="yes")]},
        {"turn_requests": [_row(branch=3)]},
        [],
    ],
)
def test_malformed_pending_answer_raises(body: Any) -> None:
    """Obj-r1-1: only a list is a queue; anything else is RequestPortError, never "empty"."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(RequestPortError):
        _port(handler).next_request("e1")


def test_successful_heartbeat_complete_and_reject_wire_contract() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"transitioned": True})

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is True
    result = TurnResult(request_id="r1", ok=True, body="b")
    assert port.complete(result, TOKEN, executor="e1") is True
    port.reject("r1", "e1", "why")
    base = "/v1/executor-pool/turn-requests/r1"
    assert sent[0] == (
        base + "/heartbeat",
        {"executor": "e1", "instance_id": "i-1", "claim_token": TOKEN},
    )
    path, body = sent[1]
    assert path == base + "/complete"
    assert (body["executor"], body["instance_id"], body["claim_token"]) == ("e1", "i-1", TOKEN)
    assert body["result"]["request_id"] == "r1" and body["result"]["body"] == "b"
    assert body["result"]["ok"] is True
    assert sent[2] == (base + "/reject", {"executor": "e1", "reason": "why"})
