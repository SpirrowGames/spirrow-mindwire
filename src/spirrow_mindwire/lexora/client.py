"""Async HTTP client for the Lexora model gateway (OpenAI-compatible).

Stage 2 (ADR-06 dogfood roadmap) wiring: the independent-naysayer
RoleAdapter (:class:`~spirrow_mindwire.adapters.naysayer_lexora.NaysayerLexoraAdapter`)
reaches the naysayer model through Lexora's ``model="naysayer"`` tier.
Lexora is an OpenAI-compatible gateway (``POST /v1/chat/completions``)
fronting several backends; the *tier name* goes in the ``model`` field.

The ``naysayer`` tier routes to **Gemini** (``gemini-3.1-pro-preview``) since
the T15 pivot — SOT per ADR-2026-06-03-17 N-4 (the earlier "DeepSeek V4-Flash"
was retired; the independent-model identity is pinned in
:data:`spirrow_mindwire.naysayer.principles.NAYSAYER_UPSTREAM_MODEL`).

Runtime target (chatroom ``T-phase2-stage2-naysayer-adapter`` msg-215):
- Default endpoint is **``http://localhost:8110``** — Lexora binds
  ``0.0.0.0`` with **no caller auth**, so on the production host (mindwire
  co-resident with Lexora on ``{{HOST_SERVICES}}``) the loopback address is
  the one that does not widen the unauthenticated surface onto the LAN /
  Tailscale net. Override via ``MINDWIRE_LEXORA_URL`` (e.g. a dev box
  reaches the server over Tailscale at ``http://{{IP_SERVICES}}:8110``,
  values via [[platform:infra-registry]]); the default must stay loopback.
- No auth header is sent (the gateway requires none from callers; its
  configured api_keys are for Lexora → upstream providers, not for us).

Error policy (per ``feedback_trust_llm_for_tool_errors`` precedent in
``phanthand/client.py``): this layer raises clean, typed exceptions and
is **fail-loud** — any non-2xx (e.g. an unknown tier → ``502`` with the
upstream's ``404 model does not exist``) becomes a
:class:`LexoraHTTPError`, never a silent empty result. The adapter maps
these onto the §3.4 Port exception catalog.

:class:`LexoraClient` does real network I/O and is exercised only by the
``-m manual`` smoke test; the adapter *logic* is unit-tested against the
:class:`LexoraChatClient` Protocol with a fake (the ``client_factory``
pattern from ``claude_code_sdk.py``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Protocol

import httpx

_DEFAULT_LEXORA_URL = "http://localhost:8110"
"""Default Lexora gateway endpoint. Loopback **by design** (no-auth surface) —
env-overridable, but the default must not be a LAN/Tailscale IP."""

# The Lexora gateway's own request timeout (long reasoning generations). This is the **single
# source of truth** for that backend fact: callers that need to relate their client timeout to the
# backend (e.g. the naysayer PR-review driver, which picks backend + margin so the client always
# outlives the backend — see ``naysayer/pr_review.py``) import THIS constant rather than re-hardcode
# 900.0, so the fact lives in one place.
LEXORA_BACKEND_TIMEOUT_SECONDS = 900.0

# Small margin baked into the *client* default so it always outlives the backend's own gateway
# timeout. 30s is the minimum headroom for the backend's 900s gateway timeout to fire and return a
# response/error before the client cuts the connection — the driver's review-specific 60s headroom
# is intentionally NOT imposed on this ad-hoc default (see ``naysayer/pr_review.py``; the client
# margin (30) and driver margin (60) are separate concepts).
_CLIENT_DEFAULT_MARGIN_SECONDS = 30.0

# Default for ad-hoc ``LexoraClient()`` use. Safe-by-default: it exceeds the backend timeout by a
# small margin, so even an ad-hoc caller that passes no explicit ``timeout_seconds`` is protected
# out-of-the-box from the client-times-out-before-the-backend race (no caller-supplied margin
# required).
_DEFAULT_TIMEOUT_SECONDS = LEXORA_BACKEND_TIMEOUT_SECONDS + _CLIENT_DEFAULT_MARGIN_SECONDS

# The request header the gateway records onto a request's cost row (``trace_id``
# column) so a caller can read exactly its own rows back. Contract with
# spirrow-lexora, T-per-turn-backend-attestation msg-5392. Lives here because
# this is the module that sends it; the preflight re-exports it.
TRACE_HEADER = "X-Mindwire-Trace"

# ADR-14 §7.3 routing declaration (thread T-D8-codex-backend-adr14-15-amendment, Bohr msg-6982 /
# msg-6984, Einstein msg-6987). Its presence says one thing: "mindwire classified this payload
# under §7.3, and the tier this request asks for is the result". It carries NO parameters — the
# tier is named only by the request's ``model`` field, so the two can never disagree (msg-6981).
# Lexora uses codex for a tier whose backend chain reaches codex only when this header is ``v1``;
# without it that tier is served by its declared unrouted backend (Gemini). It is something the
# caller declares, not something anyone authenticates: it protects against honest clients that
# are stale, misconfigured or ad hoc, not against a deliberate forger.
#
# **Off by default, set by the caller.** Only a caller whose tier came out of
# :func:`spirrow_mindwire.naysayer.n3_routing.route_tier` for THIS payload (or whose payload is
# classified in advance, i.e. the fixed preflight probe) passes ``n3_routed=True``.
N3_ROUTE_HEADER = "X-Mindwire-N3-Route"
N3_ROUTE_VALUE = "v1"


def lexora_url() -> str:
    """Resolve the Lexora URL from ``MINDWIRE_LEXORA_URL`` (env) or the default.

    Unset *or empty* falls back to :data:`_DEFAULT_LEXORA_URL` (an empty
    base URL would otherwise fail confusingly at request time).
    """
    return os.environ.get("MINDWIRE_LEXORA_URL") or _DEFAULT_LEXORA_URL


class LexoraError(Exception):
    """Base class for all Lexora client errors."""


class LexoraHTTPError(LexoraError):
    """HTTP-layer failure: network error, non-2xx status, or malformed body.

    Non-2xx is **fail-loud** (ADR-06 Stage 2 main order #1): an unknown /
    unreachable tier surfaces here rather than silently routing elsewhere.
    The upstream ``detail`` string (FastAPI error shape) is preserved in
    the message when present.
    """

    def __init__(
        self, message: str, *, status_code: int | None = None, detail: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        #: The response body's ``detail`` member, verbatim, when the body is a JSON object whose
        #: ``detail`` is a string; ``None`` otherwise. Set by ``chat_completion`` only. It is the
        #: structured input of :func:`spirrow_mindwire.lexora.hold.classify_lexora_failure`,
        #: which must never re-parse ``str(exc)`` (T-transient-naysayer-502-should-not-quarantine
        #: D-0).
        self.detail = detail


class LexoraTimeoutError(LexoraHTTPError):
    """The request did not complete within the client timeout (``httpx.TimeoutException``).

    A **subclass** of :class:`LexoraHTTPError`, so existing ``except LexoraHTTPError`` handlers
    stay backward-compatible (a timeout is still an HTTP-layer failure). It is broken out so a
    caller that wants to treat a timeout differently — e.g. the naysayer PR-review driver, which
    degrades a timed-out review to a COMMENT-hold addressed to the human (T-infra-failure-posts-
    empty-rc) instead of crashing the pipeline — can catch it *specifically* (``except
    LexoraTimeoutError``) ahead of the generic handler. Other transport failures (connect / read
    errors, etc.) remain plain :class:`LexoraHTTPError`.
    """


class LexoraAPIError(LexoraError):
    """The gateway returned 2xx but a structurally-unusable completion.

    Typical: no ``choices`` / missing ``message`` — i.e. a well-formed
    HTTP response that does not carry an assistant turn.
    """


@dataclass(frozen=True)
class ChatMessage:
    """One OpenAI-style chat message (``role`` + ``content``)."""

    role: str  # "system" / "user" / "assistant"
    content: str


@dataclass(frozen=True)
class ChatCompletion:
    """Parsed ``/v1/chat/completions`` result (the fields the adapter uses).

    ``reasoning_content`` is the reasoning model's *deliberation* — a
    **sibling** of ``content`` under ``choices[0].message`` (confirmed
    against the live gateway, msg-215 open point). It is captured for
    observability but the **reply is always ``content``**; the adapter
    never posts ``reasoning_content``.
    """

    content: str
    reasoning_content: str | None
    finish_reason: str | None
    model: str | None
    usage: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


class LexoraChatClient(Protocol):
    """Structural view of the Lexora methods the adapter drives.

    Satisfied by :class:`LexoraClient`; the adapter's unit tests inject a
    fake with the same shape (``client_factory`` pattern).
    """

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        trace_id: str | None = None,
        n3_routed: bool = False,
    ) -> ChatCompletion: ...

    async def health(self) -> dict[str, Any]: ...

    async def aclose(self) -> None: ...


def _parse_completion(payload: dict[str, Any]) -> ChatCompletion:
    """Extract a :class:`ChatCompletion` from a raw response body.

    Raises :class:`LexoraAPIError` if the 2xx body lacks an assistant turn.
    """
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LexoraAPIError(f"completion response had no choices: {payload!r}")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise LexoraAPIError(f"completion choice had no message: {choice!r}")
    content = message.get("content")
    usage = payload.get("usage")
    return ChatCompletion(
        # content may legitimately be "" / None when the budget was spent on
        # reasoning_content (finish_reason="length"); the adapter treats an
        # empty reply as a fail-loud DeliveryError, not this layer.
        content=content if isinstance(content, str) else "",
        reasoning_content=message.get("reasoning_content"),
        finish_reason=choice.get("finish_reason"),
        model=payload.get("model"),
        usage=usage if isinstance(usage, dict) else {},
        raw=payload,
    )


class LexoraClient:
    """Thin async client over the Lexora OpenAI-compatible gateway.

    Usage::

        async with LexoraClient() as client:           # MINDWIRE_LEXORA_URL or default
            result = await client.chat_completion(
                model="naysayer", messages=[...], max_tokens=4096,
            )

    A single instance is **shared** across naysayer sessions (one httpx
    connection pool) and closed once at adapter teardown via
    :meth:`aclose`.
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # ``url`` must include the scheme; without one httpx treats it as a
        # relative URL and requests fail opaquely. No Authorization header is
        # set — the gateway requires none from callers (msg-215).
        self._client = httpx.AsyncClient(
            base_url=(url if url is not None else lexora_url()).rstrip("/"),
            timeout=timeout_seconds,
            transport=transport,
        )

    @property
    def base_url(self) -> str:
        """The gateway base URL this client sends to (for route rendering, not for requests)."""
        return str(self._client.base_url).rstrip("/")

    async def __aenter__(self) -> LexoraClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        """``GET /health``. Returns the gateway's per-backend status dict."""
        try:
            resp = await self._client.get("/health")
        except httpx.TimeoutException as e:
            # TimeoutException is a subclass of RequestError, so it must be caught FIRST to wrap
            # it as the (sub)typed LexoraTimeoutError rather than the generic LexoraHTTPError.
            raise LexoraTimeoutError(f"GET /health timed out: {e}") from e
        except httpx.RequestError as e:
            raise LexoraHTTPError(f"GET /health: {e}") from e
        if resp.status_code >= 400:
            raise LexoraHTTPError(
                f"/health returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as e:
            raise LexoraHTTPError(f"/health: malformed JSON: {e}") from e
        if not isinstance(body, dict):
            raise LexoraHTTPError(f"/health: expected a JSON object, got {type(body).__name__}")
        return body

    async def stats_costs_recent(
        self, *, limit: int = 50, trace_id: str | None = None
    ) -> list[dict[str, Any]]:
        """``GET /stats/costs/recent`` — the gateway's own per-request accounting rows.

        **Why this read exists (P-2, msg-953 §3).** It is the only place in the
        system that says which backend a request actually went to, written by
        the gateway rather than by the model. A row (live shape, read
        2026-08-13)::

            {"id": 6032, "timestamp": "2026-08-13T04:29:54.899164+00:00",
             "model": "naysayer", "backend": "gemini",
             "endpoint": "/v1/chat/completions", "user_id": null,
             "tokens_input": 2, "tokens_output": 0, "cost_usd": 0.0,
             "duration_seconds": 1.96, "success": 1}

        ``backend`` is what served it. The rows come back newest-first (``id``
        descending, verified live).

        ``trace_id`` asks the gateway for only the rows recorded under that
        ``X-Mindwire-Trace`` value (T-per-turn-backend-attestation). It is
        sent as a query parameter and **not trusted**: a gateway that predates
        the filter ignores it and returns unfiltered rows, so callers select on
        the row's own ``trace_id`` column as well (see
        :func:`spirrow_mindwire.naysayer.preflight._judge`).

        Deliberately **not** added to the :class:`LexoraChatClient` Protocol:
        that Protocol describes what the naysayer *adapter* drives, and every
        existing fake implements it. The preflight declares its own narrower
        view (``LexoraPreflightClient``) over just the two methods it uses.
        """
        try:
            params: dict[str, Any] = {"limit": limit}
            if trace_id is not None:
                params["trace_id"] = trace_id
            resp = await self._client.get("/stats/costs/recent", params=params)
        except httpx.TimeoutException as e:
            # Caught before RequestError (its superclass) so it surfaces as the
            # retryable subtype — the preflight distinguishes them.
            raise LexoraTimeoutError(f"GET /stats/costs/recent timed out: {e}") from e
        except httpx.RequestError as e:
            raise LexoraHTTPError(f"GET /stats/costs/recent: {e}") from e
        if resp.status_code >= 400:
            raise LexoraHTTPError(
                f"/stats/costs/recent returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as e:
            raise LexoraHTTPError(f"/stats/costs/recent: malformed JSON: {e}") from e
        if not isinstance(body, list):
            raise LexoraHTTPError(
                f"/stats/costs/recent: expected a JSON array, got {type(body).__name__}"
            )
        return [row for row in body if isinstance(row, dict)]

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        trace_id: str | None = None,
        n3_routed: bool = False,
    ) -> ChatCompletion:
        """``POST /v1/chat/completions`` for ``model`` (a Lexora tier name).

        Fail-loud: a non-2xx status raises :class:`LexoraHTTPError` with
        the upstream ``detail`` (so an unknown tier never degrades into a
        silent fallback). Raises :class:`LexoraAPIError` if a 2xx body has
        no assistant turn.

        ``trace_id``, when given, is sent as the ``X-Mindwire-Trace`` header so
        the gateway records it on this request's cost row — the preflight reads
        its own row back by it (T-per-turn-backend-attestation).

        ``n3_routed=True`` sends ``X-Mindwire-N3-Route: v1`` (see :data:`N3_ROUTE_HEADER`). It is
        off by default: a caller that has not run the §7.3 classification for this payload must
        not declare that it has.
        """
        payload = await self.chat_completion_raw(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            trace_id=trace_id,
            n3_routed=n3_routed,
        )
        return _parse_completion(payload)

    async def chat_completion_raw(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        trace_id: str | None = None,
        n3_routed: bool = False,
    ) -> dict[str, Any]:
        """:meth:`chat_completion`'s request, returning the whole 2xx JSON object unparsed.

        The question-etiquette second stage needs Lexora's top-level ``lexora`` field
        (:func:`~spirrow_mindwire.decider.etiquette_backend.check_serving_backend`), which
        :class:`ChatCompletion` does not carry. Same errors as :meth:`chat_completion`, except
        that a body with no assistant turn is returned rather than raised.
        """
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }
        try:
            headers: dict[str, str] = {}
            if trace_id is not None:
                headers[TRACE_HEADER] = trace_id
            if n3_routed:
                headers[N3_ROUTE_HEADER] = N3_ROUTE_VALUE
            resp = await self._client.post(
                "/v1/chat/completions", json=body, headers=headers or None
            )
        except httpx.TimeoutException as e:
            # TimeoutException is a subclass of RequestError, so it must be caught FIRST to wrap
            # it as the (sub)typed LexoraTimeoutError. The naysayer driver catches this specifically
            # to degrade a timed-out review to a COMMENT-hold addressed to the human
            # (T-infra-failure-posts-empty-rc) instead of crashing.
            raise LexoraTimeoutError(f"POST /v1/chat/completions ({model}) timed out: {e}") from e
        except httpx.RequestError as e:
            raise LexoraHTTPError(f"POST /v1/chat/completions ({model}): {e}") from e
        if resp.status_code >= 400:
            detail = _error_detail(resp)
            raise LexoraHTTPError(
                f"/v1/chat/completions ({model}) returned {resp.status_code}: {detail}",
                status_code=resp.status_code,
                detail=_detail_member(resp),
            )
        try:
            payload = resp.json()
        except ValueError as e:
            raise LexoraHTTPError(f"/v1/chat/completions ({model}): malformed JSON: {e}") from e
        if not isinstance(payload, dict):
            kind = type(payload).__name__
            raise LexoraHTTPError(
                f"/v1/chat/completions ({model}): expected a JSON object, got {kind}"
            )
        return payload

    async def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /v1/decide`` — the Decider endpoint (T-decider-conductor-hook step 2).

        ``body`` is the request already assembled by
        :func:`spirrow_mindwire.decider.wire.build_decide_request` (the single builder shared by
        the live adapter and the replay script, so the two can never send different bytes). This
        method only transports it and returns the decoded JSON object.

        Same fail-loud policy as :meth:`chat_completion`: a transport failure, a non-2xx status,
        or a body that is not a JSON object raises :class:`LexoraHTTPError` (timeouts as the
        :class:`LexoraTimeoutError` subtype). Interpreting the envelope — ``provider`` /
        ``decision_id`` / ``answers`` — is the adapter's job, not this layer's.
        """
        try:
            resp = await self._client.post("/v1/decide", json=body)
        except httpx.TimeoutException as e:
            raise LexoraTimeoutError(f"POST /v1/decide timed out: {e}") from e
        except httpx.RequestError as e:
            raise LexoraHTTPError(f"POST /v1/decide: {e}") from e
        # Strictly 200 (Bohr msg-4180 §2-4: "200 以外" is a transport failure) — Lexora absorbs its
        # own provider failures into a 200 with ``provider="null"``, so any other status means the
        # endpoint itself did not answer.
        if resp.status_code != 200:
            raise LexoraHTTPError(
                f"/v1/decide returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            payload = resp.json()
        except ValueError as e:
            raise LexoraHTTPError(f"/v1/decide: malformed JSON: {e}") from e
        if not isinstance(payload, dict):
            raise LexoraHTTPError(
                f"/v1/decide: expected a JSON object, got {type(payload).__name__}"
            )
        return payload


def _detail_member(resp: httpx.Response) -> str | None:
    """The body's ``detail`` member when it is a string, else ``None`` (no best-effort text)."""
    try:
        body = resp.json()
    except ValueError:
        return None
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return str(body["detail"])
    return None


def _error_detail(resp: httpx.Response) -> str:
    """Best-effort extraction of a FastAPI ``{"detail": ...}`` error string."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])
    return str(body)[:500]


__all__ = [
    "LEXORA_BACKEND_TIMEOUT_SECONDS",
    "N3_ROUTE_HEADER",
    "N3_ROUTE_VALUE",
    "TRACE_HEADER",
    "ChatCompletion",
    "ChatMessage",
    "LexoraAPIError",
    "LexoraChatClient",
    "LexoraClient",
    "LexoraError",
    "LexoraHTTPError",
    "LexoraTimeoutError",
    "lexora_url",
]
