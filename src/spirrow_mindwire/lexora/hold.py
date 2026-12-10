"""Classify a Lexora naysayer failure, and decide whether it is a transient hold.

T-transient-naysayer-502-should-not-quarantine, design v2.1 (Bohr msg-11759 / msg-11761,
go Einstein msg-11762). This module is the ONE place that reads a Lexora failure's reason
(D-1); every consumer — the ``NaysayerBackendHeld`` raise sites (D-2), the
``MINDWIRE_LEXORA_FAILURE`` line (D-5) — takes the :class:`LexoraFailure` it returns and
never re-parses Lexora's text.

D-0 — the response shape, read from spirrow-lexora on 2026-12-11 (``origin/main`` 642e8cd and
``origin/develop`` c9772f8, identical in this respect):

* On the ``codex_only`` naysayer tier, ``FallbackBackend.chat_completions`` raises
  ``NaysayerCodexUnavailable(reason)`` (``src/lexora/backends/fallback.py``), whose message is
  built in exactly one place::

      f"naysayer codex unavailable (reason={self.reason}); this tier has no fallback (codex_only)"

  with ``f": {detail}"`` appended only when a detail is passed (only the ``unsupported``
  refusal passes one). ``/v1/chat/completions`` turns it into ``HTTPException(status_code=502,
  detail=str(e))`` (``src/lexora/api/routes.py``), i.e. a body ``{"detail": "<that message>"}``.
* ``reason`` is ``fallback_reason(exc)`` or the availability reason: ``quota_hold`` and
  ``failure_hold`` come from ``CodexBackend.codex_availability`` (an active hold), and
  ``codex_failed`` from an unclassified ``CodexFailed`` of a real run.
* There is no structured reason field and no hold-until field in the 502 body, so
  :attr:`LexoraFailure.hold_until` is always ``None`` today (D-0: a release time is used only
  when it can be read as a structured value).
* While a hold is active, ``codex_availability`` returns before ``_check_version`` and the
  request path never starts ``codex exec``: a request refused by a hold starts no codex
  subprocess. (Read from the code, not measured.)

So the only accepted form is: a :class:`~spirrow_mindwire.lexora.client.LexoraHTTPError` (not a
timeout) with ``status_code == 502`` whose structured ``detail`` member FULL-matches the fixed
grammar above, with a reason from :data:`KNOWN_REASONS`. Anything else — free text that merely
contains a token, a suffix, another status, an unknown reason — is ``None``: not determinable,
handled fail-closed by the existing path (D-0 / D-1, requirement 2).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .client import LexoraHTTPError, LexoraTimeoutError

LexoraReason = Literal["quota_hold", "failure_hold", "codex_failed"]

#: Every reason this module recognises. ``codex_failed`` is recognised (so it is shown, D-5)
#: but is NOT transient: it cannot be told apart from an expired login or a bad input (D-1).
KNOWN_REASONS: frozenset[str] = frozenset({"quota_hold", "failure_hold", "codex_failed"})

#: The reasons that wait instead of quarantining (D-1). Lexora turns a run of ``codex_failed``
#: into ``failure_hold`` by itself, so a lasting outage reaches this set on a retry.
TRANSIENT_REASONS: frozenset[str] = frozenset({"quota_hold", "failure_hold"})

_DETAIL_GRAMMAR = re.compile(
    r"naysayer codex unavailable \(reason=(?P<reason>[a-z_]+)\); "
    r"this tier has no fallback \(codex_only\)"
)

#: Prefix of the one stdout line a run ended by a Lexora failure prints (D-5). The stall-ledger
#: ``failure_class`` extractor matches this prefix and nothing else.
LEXORA_FAILURE_MARKER = "MINDWIRE_LEXORA_FAILURE"


@dataclass(frozen=True)
class LexoraFailure:
    """A Lexora failure whose reason was read from the fixed response grammar (D-1)."""

    status: int
    reason: LexoraReason
    hold_until: datetime | None = None


def classify_lexora_failure(exc: BaseException) -> LexoraFailure | None:
    """Return the recognised failure carried by ``exc`` itself, or ``None``.

    Looks at ``exc`` only — never at ``__cause__`` / ``__context__`` (D-2 v2.1), and never at
    ``str(exc)``: the input is the structured ``status_code`` / ``detail`` pair.
    Pinned by ``tests/test_lexora_hold.py::test_classify_rejects_non_exact_shapes``.
    """
    if not isinstance(exc, LexoraHTTPError) or isinstance(exc, LexoraTimeoutError):
        return None
    if exc.status_code != 502:
        return None
    detail = exc.detail
    if not isinstance(detail, str):
        return None
    match = _DETAIL_GRAMMAR.fullmatch(detail)
    if match is None:
        return None
    reason = match.group("reason")
    if reason == "quota_hold":
        return LexoraFailure(status=502, reason="quota_hold")
    if reason == "failure_hold":
        return LexoraFailure(status=502, reason="failure_hold")
    if reason == "codex_failed":
        return LexoraFailure(status=502, reason="codex_failed")
    return None


def is_transient_hold(failure: LexoraFailure | None) -> bool:
    """Whether ``failure`` waits for Lexora instead of quarantining (D-1)."""
    return failure is not None and failure.reason in TRANSIENT_REASONS


class NaysayerBackendHeld(Exception):  # noqa: N818 — name fixed by design v2.1 D-2
    """The naysayer's Lexora backend is in a transient hold; nothing was posted (D-2).

    Raised at a naysayer call boundary, before any post, in place of the error that boundary
    would otherwise raise, and chained ``from`` the original :class:`LexoraHTTPError`. Only
    this exception object itself, ending the run, maps to exit 16; a wrapper of it or an
    error raised while handling it is an ordinary failure (D-2 v2.1).
    """

    def __init__(self, failure: LexoraFailure, role: str) -> None:
        if not is_transient_hold(failure):
            raise ValueError(f"not a transient hold: {failure!r}")
        self.failure = failure
        self.role = role
        super().__init__(
            f"naysayer backend held by Lexora (reason={failure.reason}) for role {role}; "
            "nothing was posted"
        )


def lexora_failure_line(failure: LexoraFailure) -> str:
    """The one ``MINDWIRE_LEXORA_FAILURE {...}`` stdout line for ``failure`` (D-5)."""
    payload = {
        "status": failure.status,
        "lexora_reason": failure.reason,
        "hold_until": None if failure.hold_until is None else failure.hold_until.isoformat(),
    }
    return f"{LEXORA_FAILURE_MARKER} {json.dumps(payload, sort_keys=True)}"


__all__ = [
    "KNOWN_REASONS",
    "LEXORA_FAILURE_MARKER",
    "TRANSIENT_REASONS",
    "LexoraFailure",
    "LexoraReason",
    "NaysayerBackendHeld",
    "classify_lexora_failure",
    "is_transient_hold",
    "lexora_failure_line",
]
