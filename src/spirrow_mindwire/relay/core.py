"""Pure relay logic for side W (design v0.10, T-role-sessions-cannot-post-to-related-threads).

Three pieces, none with a transport or a credential:

* :func:`is_relay_message` — W-2, the receive-side test. A stored message is a relay when its
  server-written ``relay_origin`` is set AND its first line is the fixed relay header. It does not
  read any current setting (no relay principal comparison), so clearing or rotating the relay
  principal, or restarting the daemon, never changes how an already stored relay is read
  (Obj-8-2; ``tests/test_relay_core.py::test_is_relay_independent_of_settings``).
* :func:`role_error_text` — W-1 / Obj-8-3. What the role session sees for a failed relay call:
  a known ``error_type`` maps to a fixed sentence, anything else to :data:`RELAY_FAILED_TEXT`.
  Server ``message`` / ``details`` are never part of the result
  (``tests/test_relay_core.py::test_role_error_text_never_carries_server_details``).
* :class:`RelaySendGuard` — W-1, the send-side checks of one turn: a body carrying a control line
  or the relay marker is refused, and at most :data:`MAX_RELAYS_PER_TURN` sends are admitted
  (``tests/test_relay_core.py::test_guard_admits_at_most_three``). The server enforces the same
  limit per ``(origin, head)`` on its own (Obj-9-2); this guard is the cheaper first stop.

Intended reader of a relay post (OBL-CHATROOM-PRODUCER-READER-SURFACE): the participants of the
target thread. This module posts nothing; the producer that wires it to the transport must declare
the fallback surface when the target is resolved (``RelayOriginTerminal`` / ThreadResolvedError).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

MAX_RELAYS_PER_TURN = 3
"""msg-13501 condition 3: at most three relays per turn."""

RELAY_HEADER_RE = re.compile(
    r"\A<!-- mindwire:relay v1 origin=(?P<origin_project>[A-Za-z0-9][A-Za-z0-9._-]{0,199})/"
    r"(?P<origin_thread>[^\s/]+) head=(?P<head>[^\s]+) persona=(?P<persona>[^\s]+) -->\Z"
)
"""The fixed first line the server writes (magickit msg-2274 / msg-2276)."""

RELAY_MARKER = "mindwire:relay"

# Lines a relay body may not carry: they would read as a handoff / decision in the target thread.
_CONTROL_LINE_RE = re.compile(
    r"\A\s*(?:NEXT|STOP|BLOCKED-ON|CONTINUE|HUMAN-TASK|TIER-C|TIER-C-CHECK|ASK|SECURITY-BASIS)\s*:",
    re.IGNORECASE,
)

KNOWN_ERROR_TEXTS: Mapping[str, str] = {
    "RelayOriginTerminal": "relay refused: the origin thread is no longer open.",
    "RelayStaleHead": "relay refused: the turn's head message is no longer the latest.",
    "RelayNotYourTurn": "relay refused: it is not this persona's turn on the origin thread.",
    "RelayRoleNotAllowed": "relay refused: this persona may not relay.",
    "RelayTargetNotReferenced": (
        "relay refused: the target is not referenced from the origin thread by an authorised "
        "author."
    ),
    "RelayMarkerInBody": "relay refused: the body carries the relay marker.",
    "RelayPrincipalNotAllowed": "relay refused: the relay credential is not enabled.",
    "RelayIdentifierNotRepresentable": "relay refused: an identifier has an invalid form.",
    "RelayDuplicate": "relay refused: this report was already relayed to that target.",
    "RelayTurnLimit": "relay refused: this turn already relayed three reports.",
    "RelayTransport": "relay failed: the relay endpoint could not be reached.",
    "RelayAuth": "relay failed: the relay credential was not accepted.",
}
"""Obj-8-3 + Obj-9-2: the error types a role may see, each with one fixed sentence."""

RELAY_FAILED_TEXT = "relay failed. Details are kept out of this session; report it in the thread."

GUARD_CONTROL_LINE = "relay refused: the body carries a control line (NEXT:/STOP:/...)."
GUARD_MARKER = KNOWN_ERROR_TEXTS["RelayMarkerInBody"]
# msg-13726 Obj-2: the local guard counts *attempts* it let through to the transport, not
# deliveries, so it must not reuse the server's "already relayed three reports" sentence
# (tests/test_relay_server.py::test_local_limit_counts_attempts_not_deliveries).
GUARD_LIMIT = "relay refused: this turn already attempted three relays (delivered or not)."


def _first_line(content: str) -> str:
    return content.split("\n", 1)[0].rstrip("\r")


def is_relay_message(message: Mapping[str, Any]) -> bool:
    """W-2: ``relay_origin`` is non-null AND the first line is the fixed header."""
    if message.get("relay_origin") is None:
        return False
    content = message.get("content")
    if not isinstance(content, str):
        return False
    return RELAY_HEADER_RE.fullmatch(_first_line(content)) is not None


def role_error_text(error_type: object) -> str:
    """W-1 / Obj-8-3: a fixed sentence for ``error_type``; never any server-supplied text."""
    if isinstance(error_type, str):
        return KNOWN_ERROR_TEXTS.get(error_type, RELAY_FAILED_TEXT)
    return RELAY_FAILED_TEXT


@dataclass
class RelaySendGuard:
    """Send-side checks for one turn. A fresh guard per dispatched turn."""

    limit: int = MAX_RELAYS_PER_TURN
    _admitted: int = field(default=0, init=False)

    def check(self, body: str) -> str | None:
        """Return a refusal text, or ``None`` and count the send as admitted."""
        if RELAY_MARKER in body:
            return GUARD_MARKER
        if any(_CONTROL_LINE_RE.match(line) for line in body.splitlines()):
            return GUARD_CONTROL_LINE
        if self._admitted >= self.limit:
            return GUARD_LIMIT
        self._admitted += 1
        return None


def drop_relay_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """W-2: the messages that take part in progress — every one :func:`is_relay_message` rejects.

    A relay is a ``report`` posted from another thread; it never carries a handoff, so the
    conductor must read the thread's head as if the relay were not there
    (``tests/test_relay_core.py::test_drop_relay_keeps_the_head_handoff``).
    """
    return [m for m in messages if not is_relay_message(m)]
