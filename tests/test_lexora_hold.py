"""D-0 / D-1 of T-transient-naysayer-502-should-not-quarantine: the Lexora failure classifier."""

from __future__ import annotations

import json

import httpx
import pytest

from spirrow_mindwire.lexora.client import LexoraClient, LexoraHTTPError, LexoraTimeoutError
from spirrow_mindwire.lexora.hold import (
    LEXORA_FAILURE_MARKER,
    LexoraFailure,
    NaysayerBackendHeld,
    classify_lexora_failure,
    is_transient_hold,
    lexora_failure_line,
)


def _detail(reason: str) -> str:
    # Verbatim from spirrow-lexora src/lexora/backends/fallback.py NaysayerCodexUnavailable.
    return f"naysayer codex unavailable (reason={reason}); this tier has no fallback (codex_only)"


def _err(detail: str | None, status: int | None = 502) -> LexoraHTTPError:
    return LexoraHTTPError("whatever text", status_code=status, detail=detail)


@pytest.mark.parametrize("reason", ["quota_hold", "failure_hold", "codex_failed"])
def test_classify_reads_each_known_reason(reason: str) -> None:
    failure = classify_lexora_failure(_err(_detail(reason)))
    assert failure == LexoraFailure(status=502, reason=reason)  # type: ignore[arg-type]
    assert failure is not None and failure.hold_until is None


def test_only_quota_and_failure_hold_are_transient() -> None:
    assert is_transient_hold(classify_lexora_failure(_err(_detail("quota_hold"))))
    assert is_transient_hold(classify_lexora_failure(_err(_detail("failure_hold"))))
    assert not is_transient_hold(classify_lexora_failure(_err(_detail("codex_failed"))))
    assert not is_transient_hold(None)


@pytest.mark.parametrize(
    "exc",
    [
        # A token inside free text is not a reason (Obj-1-5).
        _err("not quota_hold; upstream returned an unknown error"),
        _err(f"prefix {_detail('quota_hold')}"),
        _err(_detail("quota_hold") + ": extra"),
        _err(_detail("quota_hold") + "\n"),
        # Unknown reasons / other statuses / no structured detail.
        _err(_detail("slot_hold")),
        _err(_detail("quota")),
        _err(_detail("unknown")),
        _err(_detail("quota_hold"), status=500),
        _err(_detail("quota_hold"), status=None),
        _err(None),
        # The message text is never read: a perfect message with no detail member is nothing.
        LexoraHTTPError(f"returned 502: {_detail('quota_hold')}", status_code=502),
        LexoraTimeoutError("timed out", status_code=502, detail=_detail("quota_hold")),
        RuntimeError(_detail("quota_hold")),
    ],
)
def test_classify_rejects_non_exact_shapes(exc: BaseException) -> None:
    assert classify_lexora_failure(exc) is None


def test_classify_does_not_follow_the_chain() -> None:
    held = _err(_detail("quota_hold"))
    try:
        try:
            raise held
        except LexoraHTTPError as inner:
            raise RuntimeError("state save failed") from inner
    except RuntimeError as outer:
        assert outer.__cause__ is held
        assert classify_lexora_failure(outer) is None


@pytest.mark.anyio
async def test_chat_completion_carries_the_detail_member() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": _detail("failure_hold")})

    transport = httpx.MockTransport(handler)
    client = LexoraClient("http://lexora.invalid", transport=transport)
    try:
        with pytest.raises(LexoraHTTPError) as info:
            await client.chat_completion(model="naysayer", messages=[], max_tokens=1)
    finally:
        await client.aclose()
    assert info.value.status_code == 502
    assert info.value.detail == _detail("failure_hold")
    failure = classify_lexora_failure(info.value)
    assert failure is not None and failure.reason == "failure_hold"


@pytest.mark.anyio
async def test_chat_completion_detail_is_none_for_a_non_string_detail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": [{"msg": _detail("quota_hold")}]})

    client = LexoraClient("http://lexora.invalid", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(LexoraHTTPError) as info:
            await client.chat_completion(model="naysayer", messages=[], max_tokens=1)
    finally:
        await client.aclose()
    assert info.value.detail is None
    assert classify_lexora_failure(info.value) is None


def test_backend_held_refuses_a_non_transient_failure() -> None:
    with pytest.raises(ValueError):
        NaysayerBackendHeld(LexoraFailure(status=502, reason="codex_failed"), "naysayer")
    held = NaysayerBackendHeld(LexoraFailure(status=502, reason="quota_hold"), "naysayer")
    assert held.failure.reason == "quota_hold" and held.role == "naysayer"


def test_failure_line_shape() -> None:
    line = lexora_failure_line(LexoraFailure(status=502, reason="codex_failed"))
    marker, _, body = line.partition(" ")
    assert marker == LEXORA_FAILURE_MARKER
    assert json.loads(body) == {"status": 502, "lexora_reason": "codex_failed", "hold_until": None}
    assert "\n" not in line


def test_display_walks_the_chain_but_is_bounded() -> None:
    from spirrow_mindwire.lexora.hold import lexora_failure_for_display

    inner = _err(_detail("codex_failed"))
    try:
        try:
            raise inner
        except LexoraHTTPError as e1:
            raise RuntimeError("wrapped") from e1
    except RuntimeError as outer:
        found = lexora_failure_for_display(outer)
    assert found is not None and found.reason == "codex_failed"
    held = NaysayerBackendHeld(LexoraFailure(status=502, reason="failure_hold"), "naysayer")
    assert lexora_failure_for_display(held) == held.failure
    # A cycle or an over-long chain ends with None, never a hang.
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert lexora_failure_for_display(a) is None
    head: BaseException = inner
    for i in range(20):
        nxt = RuntimeError(str(i))
        nxt.__cause__ = head
        head = nxt
    assert lexora_failure_for_display(head) is None
    assert lexora_failure_for_display(RuntimeError("unrelated")) is None
