"""Executor-side HTTP adapter for Magickit's turn requests (ADR-2026-10-09-23 unit 4c-3a).

Not wired into the tick or the CLI yet: ``executor_tick_cli`` still refuses request
handling until 4c-3c (msg-13390). Endpoints follow spirrow-magickit ``0d87a7f``
``src/magickit/executor_pool/api.py`` (:244-262 bodies, :354-398 routes).

- claim sends ``claim_token_capable: true``
  (``tests/test_executor_request_http.py::test_claim_sends_capability_and_returns_token``).
- A 409 or 422 to heartbeat or complete answers ``False`` and is sent once
  (``tests/test_executor_request_http.py::test_refused_complete_and_heartbeat_are_sent_once``).
- A 422's log line carries each ``detail`` entry's ``type`` and ``field`` and no other response
  text or token (Obj-35-2;
  ``tests/test_executor_request_http.py::test_422_log_carries_type_and_field_only``).
- A request id that is not one URL path segment is not sent
  (``tests/test_executor_request_http.py::test_bad_request_id_never_reaches_the_client``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

import httpx

from ..config import executor_name_fits_url, redact_url_userinfo
from .executor_port import ClaimGrant, TurnRequest, TurnResult

logger = logging.getLogger(__name__)

TURN_REQUESTS_PATH = "/v1/executor-pool/turn-requests"
DEFAULT_TIMEOUT_SECONDS = 10.0
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


# Obj-r1-3: a 422 diagnostic keeps only values from these fixed sets; anything else (which a
# malformed endpoint could fill with the submitted token) is replaced by "other".
# Pinned by tests/test_executor_request_http.py::test_422_log_replaces_unknown_values.
_422_TYPES = frozenset(
    {
        "missing",
        "string_type",
        "bool_type",
        "dict_type",
        "literal_error",
        "extra_forbidden",
        "value_error",
        "string_too_short",
        "string_too_long",
        "string_pattern_mismatch",
    }
)
_422_FIELDS = frozenset(
    {
        "executor",
        "instance_id",
        "identity",
        "claim_token_capable",
        "claim_token",
        "result",
        "reason",
    }
)


class RequestPortError(RuntimeError):
    """Magickit did not answer usably (transport error, 5xx, unreadable body)."""


def redacted_422(response: httpx.Response) -> list[tuple[str, str | None]]:
    """``(type, field)`` per 422 ``detail`` entry; nothing else of the body survives."""
    try:
        body = response.json()
    except (ValueError, RecursionError):
        # tests/test_executor_request_http.py::test_422_with_unparseable_body_is_still_a_refusal
        return []
    detail = body.get("detail") if isinstance(body, Mapping) else None
    out: list[tuple[str, str | None]] = []
    if isinstance(detail, list):
        for entry in detail:
            if not isinstance(entry, Mapping):
                continue
            typ = entry.get("type")
            fld = entry.get("field")
            out.append(
                (
                    typ if isinstance(typ, str) and typ in _422_TYPES else "other",
                    (
                        fld
                        if isinstance(fld, str) and fld in _422_FIELDS
                        else (None if fld is None else "other")
                    ),
                )
            )
    return out


class HttpRequestPort:
    def __init__(
        self,
        base_url: str,
        *,
        instance_id: str,
        identity: str,
        client: httpx.Client | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not base_url or not instance_id or not identity:
            raise ValueError("HttpRequestPort needs base URL, instance_id and identity")
        self._base = base_url.rstrip("/") + TURN_REQUESTS_PATH
        self._instance_id = instance_id
        self._identity = identity
        self._client = client
        self._timeout = timeout

    # -- transport -------------------------------------------------------------------------------

    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            if self._client is not None:
                return self._client.request(method, url, **kw)
            with httpx.Client(timeout=self._timeout) as client:
                return client.request(method, url, **kw)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise RequestPortError(
                redact_url_userinfo(f"{method} {url}: {type(exc).__name__}")
            ) from None

    def _post(self, request_id: str, op: str, body: dict[str, Any]) -> httpx.Response | None:
        """The 200 response, or ``None`` for a 409 / 422 (logged, never re-sent)."""
        if not _REQUEST_ID.fullmatch(request_id):
            raise RequestPortError(f"{op}: request id is not one URL path segment")
        url = f"{self._base}/{request_id}/{op}"
        response = self._send("POST", url, json=body)
        if response.status_code == 200:
            return response
        if response.status_code == 409:
            logger.warning("turn request %s %s: refused (409)", request_id, op)
            return None
        if response.status_code == 422:
            logger.warning(
                "turn request %s %s: refused (422) %s", request_id, op, redacted_422(response)
            )
            return None
        raise RequestPortError(f"POST {op}: HTTP {response.status_code}")

    # -- port ------------------------------------------------------------------------------------

    def next_request(self, executor: str) -> TurnRequest | None:
        if not executor_name_fits_url(executor):
            raise RequestPortError("executor name is not one URL path segment")
        response = self._send(
            "GET", self._base, params={"executor": executor, "state": "pending", "limit": 1}
        )
        if response.status_code != 200:
            raise RequestPortError(f"GET turn-requests: HTTP {response.status_code}")
        try:
            rows = response.json().get("turn_requests")
        except (ValueError, AttributeError):
            raise RequestPortError("GET turn-requests: unreadable body") from None
        if not isinstance(rows, list):
            raise RequestPortError("GET turn-requests: turn_requests is not a list")
        if not rows:
            return None
        return turn_request_from_row(rows[0])

    def claim(self, request_id: str, executor: str) -> ClaimGrant | None:
        response = self._post(
            request_id,
            "claim",
            {
                "executor": executor,
                "instance_id": self._instance_id,
                "identity": self._identity,
                "claim_token_capable": True,
            },
        )
        if response is None:
            return None
        try:
            token = response.json().get("claim_token")
        except (ValueError, AttributeError):
            token = None
        return ClaimGrant(request_id=request_id, claim_token=token)

    def reject(self, request_id: str, executor: str, reason: str) -> None:
        self._post(request_id, "reject", {"executor": executor, "reason": reason})

    def heartbeat(self, request_id: str, executor: str, claim_token: str) -> bool:
        body = {"executor": executor, "instance_id": self._instance_id, "claim_token": claim_token}
        return self._post(request_id, "heartbeat", body) is not None

    def complete(self, result: TurnResult, claim_token: str, *, executor: str) -> bool:
        body = {
            "executor": executor,
            "instance_id": self._instance_id,
            "claim_token": claim_token,
            "result": asdict(result),
        }
        return self._post(result.request_id, "complete", body) is not None


def turn_request_from_row(row: Any) -> TurnRequest:
    """Magickit's row as a :class:`TurnRequest`; :class:`RequestPortError` when a field is
    missing or of the wrong type (fail closed: the tick takes nothing).

    Row columns: ``id``, ``project``, ``thread_id``, ``tag``. Payload keys (written by the
    Conductor, 4c-3c): ``role``, ``handoff_msg_id``, optional ``branch``,
    ``branch_overridden``, ``stranded_sha``, ``stranded_on``. Payload keys other than those are
    kept in ``payload``.
    """
    if not isinstance(row, Mapping):
        raise RequestPortError("turn request row is not an object")
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        raise RequestPortError("turn request payload is not an object")

    def _str(src: Mapping[str, Any], key: str) -> str:
        value = src.get(key)
        if not isinstance(value, str) or not value:
            raise RequestPortError(f"turn request field {key} is not a non-empty string")
        return value

    def _opt(key: str) -> str | None:
        value = payload.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise RequestPortError(f"turn request field {key} is not a string")
        return value

    overridden = payload.get("branch_overridden", False)
    if not isinstance(overridden, bool):
        raise RequestPortError("turn request field branch_overridden is not a boolean")
    return TurnRequest(
        request_id=_str(row, "id"),
        thread_id=_str(row, "thread_id"),
        project=_str(row, "project"),
        role=_str(payload, "role"),
        tag=_str(row, "tag"),
        handoff_msg_id=_str(payload, "handoff_msg_id"),
        payload=dict(payload),
        branch=_opt("branch"),
        branch_overridden=overridden,
        stranded_sha=_opt("stranded_sha"),
        stranded_on=_opt("stranded_on"),
    )
