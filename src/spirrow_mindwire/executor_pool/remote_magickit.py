"""The real Magickit adapters behind :mod:`.remote` (ADR-2026-10-09-23 unit 4c; design v6).

Two adapters, one per boundary of :class:`~.remote.RemoteTurnDriver`:

* :class:`HttpTurnRequestClient` — :class:`~.remote.TurnRequestClient` over Magickit's
  ``/v1/executor-pool/turn-requests`` HTTP surface (spirrow-magickit #158 / #175,
  ``src/magickit/executor_pool/api.py`` at ``1a7684a``). The calls and their answers:

  * ``create`` — ``POST /turn-requests`` with ``id`` = the request id: 201 (written) and 200
    (replayed) answer the row; 409 ``{"error"}`` is a named conflict.
  * ``withdraw`` — ``PUT /turn-requests/{id}/withdrawal``: 200 ``{"outcome", "turn_request"}``;
    409 ``{"error"}`` is a named conflict.
  * ``status`` — ``GET /turn-requests/{id}``: 200 the row; 404 ``None``.
  * ``ack`` — ``POST /turn-requests/{id}/ack``: 200 the row; 404 ``None``; 409 a named conflict.
  * ``mark_lost`` — ``POST /turn-requests/{id}/lost``: 200 ``{"transitioned": true}`` is
    ``True``; 409 ``{"transitioned": false}`` is ``False``. A body that contradicts its code
    (200 with ``false``) or lacks the boolean is a :class:`TurnRequestProtocolError`: a refused
    transition read as success would park a request whose completion won the race. Pinned by
    ``tests/test_executor_remote_magickit.py::test_contradictory_lost_answer_is_a_protocol_error``.

  A transport error, a timeout or a 5xx is :class:`~.remote.TurnRequestUnreachableError` (the
  driver stays where it is and retries next tick). Any other answer — a 422, an unexpected code,
  a body that is not the documented shape — is :class:`TurnRequestProtocolError`: it is a
  contract break between the two repositories, not a state the design has, so it propagates.
  Pinned by ``tests/test_executor_remote_magickit.py::test_transport_error_and_5xx_are_unreachable``
  and ``::test_contract_breaks_are_protocol_errors_not_retried``.

* :class:`MagickitRemotePoster` — :class:`~.remote.RemotePoster` over the
  ``chatroom_post_message`` MCP tool with ``idempotency_key`` (Magickit #175). Only this path
  sends the key (v6 §4); :class:`~spirrow_mindwire.magickit.gateway.MagickitChatroomGateway`
  is unchanged.

The row's ``id`` is read as :attr:`~.remote.RequestRow.request_id` and must be the id the call
was about: a row for another request is a :class:`TurnRequestProtocolError` on every call that
returns one (create, withdrawal, status, ack). Pinned by
``tests/test_executor_remote_magickit.py::test_row_for_another_request_is_a_protocol_error``.
``status`` is Magickit's caller-facing name (``pending``, ``claimed``, ``completed``, ``acked``,
``rejected``, ``withdrawn``, ``lost``), read as-is; any other string is a
:class:`TurnRequestProtocolError`, never a wait. Pinned by
``tests/test_executor_remote_magickit.py::test_unknown_row_status_is_a_protocol_error``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, cast, get_args

import httpx

from ..conductor.disposition import body_disposition
from ..magickit.client import MagickitMcpError, McpToolCaller
from ..magickit.gateway import DISPOSITION_UNAVAILABLE_ERROR, DISPOSITION_VALUE_ERRORS
from ..value_objects import Role
from .remote import (
    PostAnswer,
    RequestRow,
    TurnRequestConflictError,
    TurnRequestUnreachableError,
    WithdrawOutcome,
)

logger = logging.getLogger(__name__)

TURN_REQUESTS_PATH = "/v1/executor-pool/turn-requests"

#: The client timeout of one call. The driver retries on the next tick, so a short bound keeps
#: one unanswered Magickit from holding the Conductor's tick.
DEFAULT_TIMEOUT_SECONDS = 10.0

_WITHDRAW_OUTCOMES: tuple[str, ...] = get_args(WithdrawOutcome)

#: Magickit's caller-facing row statuses — the whole vocabulary. Any other is a contract break.
ROW_STATUSES: frozenset[str] = frozenset(
    {"pending", "claimed", "completed", "acked", "rejected", "withdrawn", "lost"}
)

#: The row statuses each withdrawal outcome may come with. ``withdrawn`` means the request will
#: never run: its row is ``withdrawn``, or ``rejected`` (refused before any claim). ``claimed``
#: comes with a ``claimed`` row; ``completed`` with a row past its run (``completed``, ``acked``,
#: ``lost``). Any other pair is a contract break — above all ``withdrawn`` with a running row,
#: on which the driver would reselect and run the turn twice. Pinned by
#: ``tests/test_executor_remote_magickit.py::test_contradictory_withdrawal_is_a_protocol_error``.
_WITHDRAW_ROW_STATUSES: dict[str, frozenset[str]] = {
    "withdrawn": frozenset({"withdrawn", "rejected"}),
    "claimed": frozenset({"claimed"}),
    "completed": frozenset({"completed", "acked", "lost"}),
}

#: Magickit #175's refusal of a key whose stored post was made with other arguments.
IDEMPOTENCY_KEY_REUSED = "IdempotencyKeyReused"

#: The refusals after which the remote reply is sent again without its ``disposition``.
RETRY_WITHOUT_DISPOSITION = DISPOSITION_VALUE_ERRORS | {
    DISPOSITION_UNAVAILABLE_ERROR,
    IDEMPOTENCY_KEY_REUSED,
}


class TurnRequestProtocolError(RuntimeError):
    """Magickit answered something the turn-request contract does not have (a 422, an unknown
    code, a malformed body). Not retried: the two sides disagree about the API."""


def _row(data: Any, expected_id: str) -> RequestRow:
    if not isinstance(data, Mapping):
        raise TurnRequestProtocolError(f"turn request row is not an object: {data!r}")
    request_id = data.get("id")
    status = data.get("status")
    if not isinstance(request_id, str) or not isinstance(status, str):
        raise TurnRequestProtocolError(f"turn request row lacks id/status: {data!r}")
    if status not in ROW_STATUSES:
        raise TurnRequestProtocolError(f"turn request row has an unknown status: {status!r}")
    if request_id != expected_id:
        raise TurnRequestProtocolError(
            f"asked about turn request {expected_id}, answered with {request_id}"
        )
    result = data.get("result")
    if result is not None and not isinstance(result, Mapping):
        raise TurnRequestProtocolError(f"turn request result is not an object: {result!r}")
    reason = data.get("reject_reason")
    return RequestRow(
        request_id=request_id,
        status=status,
        result=result,
        reject_reason=reason if isinstance(reason, str) else None,
    )


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise TurnRequestProtocolError(
            f"{response.request.method} {response.request.url.path}: "
            f"{response.status_code} with a body that is not JSON"
        ) from exc


def _conflict(response: httpx.Response) -> TurnRequestConflictError:
    data = _json(response)
    error = data.get("error") if isinstance(data, Mapping) else None
    if not isinstance(error, str):
        raise TurnRequestProtocolError(
            f"{response.request.url.path}: 409 without a named error: {data!r}"
        )
    return TurnRequestConflictError(error)


def _unexpected(response: httpx.Response) -> TurnRequestProtocolError:
    return TurnRequestProtocolError(
        f"{response.request.method} {response.request.url.path}: "
        f"unexpected {response.status_code}: {response.text[:300]}"
    )


class HttpTurnRequestClient:
    """:class:`~.remote.TurnRequestClient` over Magickit's HTTP surface.

    ``base_url`` is Magickit's HTTP root (the part before ``/v1``). The ``httpx.AsyncClient``
    may be injected (tests pass one on an ``httpx.MockTransport``); otherwise one is made per
    call. Pinned by ``tests/test_executor_remote_magickit.py``.
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not base_url:
            raise ValueError("HttpTurnRequestClient needs Magickit's base URL")
        self._base = base_url.rstrip("/") + TURN_REQUESTS_PATH
        self._client = client
        self._timeout = timeout

    async def _send(self, method: str, path: str, body: Mapping[str, Any] | None) -> httpx.Response:
        url = self._base + path
        try:
            if self._client is not None:
                response = await self._client.request(method, url, json=body)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.request(method, url, json=body)
        except httpx.HTTPError as exc:
            raise TurnRequestUnreachableError(
                f"{method} {path}: {type(exc).__name__}: {exc}"
            ) from exc
        if response.status_code >= 500:
            raise TurnRequestUnreachableError(f"{method} {path}: {response.status_code}")
        return response

    async def create(
        self,
        *,
        request_id: str,
        project: str,
        thread_id: str,
        executor: str,
        tag: str,
        payload: Mapping[str, Any],
    ) -> RequestRow:
        response = await self._send(
            "POST",
            "",
            {
                "id": request_id,
                "project": project,
                "thread_id": thread_id,
                "executor": executor,
                "tag": tag,
                "payload": dict(payload),
            },
        )
        if response.status_code in (200, 201):
            return _row(_json(response), request_id)
        if response.status_code == 409:
            raise _conflict(response)
        raise _unexpected(response)

    async def withdraw(
        self, *, request_id: str, project: str, thread_id: str, executor: str
    ) -> tuple[WithdrawOutcome, RequestRow]:
        response = await self._send(
            "PUT",
            f"/{request_id}/withdrawal",
            {"project": project, "thread_id": thread_id, "executor": executor},
        )
        if response.status_code == 409:
            raise _conflict(response)
        if response.status_code != 200:
            raise _unexpected(response)
        data = _json(response)
        outcome = data.get("outcome") if isinstance(data, Mapping) else None
        if outcome not in _WITHDRAW_OUTCOMES:
            raise TurnRequestProtocolError(f"withdrawal answered an unknown outcome: {data!r}")
        row = _row(data.get("turn_request"), request_id)
        if row.status not in _WITHDRAW_ROW_STATUSES[outcome]:
            raise TurnRequestProtocolError(
                f"withdrawal answered {outcome} with a row in status {row.status}"
            )
        return cast(WithdrawOutcome, outcome), row

    async def status(self, request_id: str) -> RequestRow | None:
        response = await self._send("GET", f"/{request_id}", None)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _unexpected(response)
        return _row(_json(response), request_id)

    async def ack(self, request_id: str) -> RequestRow | None:
        response = await self._send("POST", f"/{request_id}/ack", None)
        if response.status_code == 404:
            return None
        if response.status_code == 409:
            raise _conflict(response)
        if response.status_code != 200:
            raise _unexpected(response)
        return _row(_json(response), request_id)

    async def mark_lost(self, request_id: str) -> bool:
        response = await self._send("POST", f"/{request_id}/lost", None)
        if response.status_code not in (200, 409):
            raise _unexpected(response)
        expected: bool = response.status_code == 200
        data = _json(response)
        transitioned = data.get("transitioned") if isinstance(data, Mapping) else None
        if not isinstance(transitioned, bool) or transitioned is not expected:
            raise TurnRequestProtocolError(
                f"lost transition answered {response.status_code} with {data!r}"
            )
        return expected


def _answer(result: Any) -> PostAnswer:
    msg = result.get("msg") if isinstance(result, Mapping) else None
    msg_id = msg.get("msg_id") if isinstance(msg, Mapping) else None
    if not isinstance(msg_id, str) or not msg_id:
        raise MagickitMcpError(f"chatroom_post_message returned no msg_id: {result!r}")
    # A replayed answer carries msg_id / thread_id / author / closes_thread only (Magickit
    # #175): nothing but the id is read from it (msg-12063 §2).
    return PostAnswer(msg_id=msg_id, replayed=result.get("replayed") is True)


class MagickitRemotePoster:
    """:class:`~.remote.RemotePoster` over ``chatroom_post_message`` with ``idempotency_key``.

    The arguments are the ones :class:`~spirrow_mindwire.magickit.gateway.MagickitChatroomGateway`
    sends for a role's reply (``msg_type``, ``author``, ``content``, ``reply_to``, ``role``,
    ``disposition``), plus the key. Magickit hashes the arguments under the key and refuses a
    retry whose arguments differ (``IdempotencyKeyReused``), so every argument must be a function
    of what the driver passes: the two that depend on this poster's configuration
    (``msg_type`` and ``disposition``) come from :meth:`post_options`, which the driver saves
    before the first send and passes back on every re-send — a restart with another
    ``reply_msg_type`` or without a roster re-sends what was stored. The disposition is computed
    with ``posted_at=None`` (no clock; a legacy ``NEXT: none`` then carries none). Pinned by
    ``tests/test_executor_remote_magickit.py::test_poster_arguments_are_identical_on_retry`` and
    ``::test_saved_options_survive_a_restart_with_another_configuration``.

    A refused disposition is answered as the gateway answers it: the post is sent again without
    the field (:data:`RETRY_WITHOUT_DISPOSITION`). A refused call writes nothing, so a retry
    after a restart reaches the stored post by one of the two forms. Pinned by
    ``tests/test_executor_remote_magickit.py::test_key_reused_retries_without_disposition``.
    :class:`~spirrow_mindwire.magickit.client.ThreadResolvedError` propagates; the driver owns
    the fallback surface for it (:mod:`.remote`'s module docstring).
    """

    def __init__(
        self,
        mcp: McpToolCaller,
        *,
        reply_msg_type: str = "report",
        roster: Mapping[str, Role] | None = None,
    ) -> None:
        self._mcp = mcp
        self._reply_msg_type = reply_msg_type
        self._roster = roster

    def post_options(self, *, body: str) -> Mapping[str, Any]:
        """``msg_type`` and the ``disposition`` (``None`` when there is no roster or the body
        has none) — JSON values, saved by the driver before the first send."""
        disposition = (
            body_disposition(body, self._roster, posted_at=None)
            if self._roster is not None
            else None
        )
        return {"msg_type": self._reply_msg_type, "disposition": disposition}

    async def post(
        self,
        *,
        project: str,
        thread_id: str,
        author: str,
        role: str,
        body: str,
        reply_to: str,
        idempotency_key: str,
        options: Mapping[str, Any],
    ) -> PostAnswer:
        msg_type = options.get("msg_type")
        if not isinstance(msg_type, str) or not msg_type:
            raise ValueError(f"remote reply {idempotency_key}: options carry no msg_type")
        arguments: dict[str, Any] = {
            "project": project,
            "thread_id": thread_id,
            "msg_type": msg_type,
            "author": author,
            "content": body,
            "reply_to": reply_to,
            "idempotency_key": idempotency_key,
        }
        if role:
            arguments["role"] = role
        disposition = options.get("disposition")
        if disposition is None:
            return _answer(await self._mcp.call_tool("chatroom_post_message", arguments))
        try:
            result = await self._mcp.call_tool(
                "chatroom_post_message", {**arguments, "disposition": disposition}
            )
        except MagickitMcpError as exc:
            # Two refusals are answered by sending the same post without the field: the
            # disposition's own refusals (as the gateway does), and ``IdempotencyKeyReused`` —
            # an earlier attempt under this key was stored without it (its disposition was
            # refused then). If that send is refused in turn the error propagates, the driver
            # stays ``posting`` and the next tick starts again from the full form.
            if exc.error_type not in RETRY_WITHOUT_DISPOSITION:
                raise
            logger.error(
                "remote reply %s: post with disposition refused (%s) — sending it without",
                idempotency_key,
                exc.error_type,
            )
            result = await self._mcp.call_tool("chatroom_post_message", arguments)
        return _answer(result)


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "IDEMPOTENCY_KEY_REUSED",
    "RETRY_WITHOUT_DISPOSITION",
    "ROW_STATUSES",
    "TURN_REQUESTS_PATH",
    "HttpTurnRequestClient",
    "MagickitRemotePoster",
    "TurnRequestProtocolError",
]
