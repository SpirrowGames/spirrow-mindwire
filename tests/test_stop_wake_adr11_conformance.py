"""S3b-3 (Bohr msg-6523 §2): mindwire's wake lookup reaches magickit's conclusion (ADR-11).

The gateway sends a parsed ``BLOCKED-ON: <arm> <ref>`` + ``NEXT: <w>`` to magickit as
``disposition.wake`` (the legacy ``STOP: blocked-on … wake:<w>`` line is no longer read),
and magickit refuses a wake that is not a registered identity (``DispositionWakeUnknownError``).
magickit's rule, copied below from the source, is: look the wake up as given; if the registry
says "not registered", look it up again by its ADR-11 key. If mindwire resolved a different set
of spellings, one of two things would go wrong silently:

* mindwire accepts a spelling magickit refuses → a refused disposition (the gateway then re-posts
  without it, PR #455, so the stop is recorded with no disposition);
* magickit accepts a spelling mindwire refuses → the wait is refused (MALFORMED) and nothing is
  sent for a stop magickit would have recorded.

Sources, both read at spirrow-magickit ``eda77a8ba1dcb5be331970d62f4be3762b286e53``
(main, 2026-10-04):

* ``src/magickit/mcp/tools/chatroom.py`` ``_lookup_wake`` (L1637-1650) — modelled by
  :func:`_magickit_lookup_wake`;
* ``tests/unit/test_disposition_gate.py`` — the registry (``_REGISTRY``) and the wake vectors of
  ``test_unregistered_wake_is_refused`` / ``test_wake_is_matched_by_its_adr11_key`` /
  ``test_registered_wake_spelling_is_looked_up_once``, copied into :data:`_MAGICKIT_WAKE_VECTORS`.

The ADR-11 key itself is pinned by ``tests/fixtures/adr11_normalize_vectors.json`` (canonical in
this repository, copied by magickit); its vectors are reused here as wake spellings. The
ADR-2026-05-29-11 body is not readable from this repository, so nothing here is checked against
its text — only against magickit's code and tests named above.

What is compared is *existence* (is the wake a registered identity?). The two further rules
mindwire applies on top — no ``human`` wake (B-5) and no implementer wake (S3b-2) — are
mindwire's own and are pinned in ``test_terminal_forms.py`` /
``test_stop_disposition_slice3b.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spirrow_mindwire.conductor.disposition import disposition_payload
from spirrow_mindwire.conductor.handoff import (
    HUMAN_TOKEN,
    NONE_TOKEN,
    MalformedHandoff,
    StopStatus,
    _wake_lookup,
    parse_next_token,
    resolve_handoff,
)
from spirrow_mindwire.identity import normalize_identity_key
from spirrow_mindwire.value_objects import Role

_VECTORS = Path(__file__).resolve().parent / "fixtures" / "adr11_normalize_vectors.json"

#: magickit ``_REGISTRY`` (test_disposition_gate.py), the agent identities only — a human
#: identity can never be a mindwire wake (B-5), so it has no mindwire roster role to map to.
_MAGICKIT_AGENT_REGISTRY = ("Heisenberg", "pr-gate-relay")

#: (wake as written, magickit verdict: registered?) — from the three magickit tests named above.
_MAGICKIT_WAKE_VECTORS: tuple[tuple[str, bool], ...] = (
    ("Nobody", False),
    ("none", False),
    ("Einstien", False),
    ("PR_Gate_Relay", True),
    ("Heisenberg", True),
)


def _magickit_lookup_wake(registry: frozenset[str], wake: str) -> str | None:
    """magickit ``_lookup_wake``: as given, then by the ADR-11 key. Returns the record found."""
    if wake in registry:
        return wake
    key = normalize_identity_key(wake)
    if not key or key == wake:
        return None
    return key if key in registry else None


def _roster(names: tuple[str, ...] | list[str]) -> dict[str, Role]:
    # The role is irrelevant to existence; proposer keeps every name wake-eligible.
    return dict.fromkeys(names, Role.PROPOSER)


@pytest.mark.parametrize(("wake", "registered"), _MAGICKIT_WAKE_VECTORS)
def test_wake_existence_matches_magickits_tests(wake: str, registered: bool) -> None:
    registry = frozenset(_MAGICKIT_AGENT_REGISTRY)
    assert (_magickit_lookup_wake(registry, wake) is not None) is registered  # the copied model
    assert (_wake_lookup(_roster(_MAGICKIT_AGENT_REGISTRY), wake) is not None) is registered


@pytest.mark.parametrize(("wake", "registered"), _MAGICKIT_WAKE_VECTORS)
def test_the_wake_mindwire_sends_is_one_magickit_finds(wake: str, registered: bool) -> None:
    """Whatever mindwire sends is the roster's canonical spelling, which magickit finds as is."""
    handoff = resolve_handoff(
        f"x\n\nBLOCKED-ON: thread T-a\nNEXT: {wake}", _roster(_MAGICKIT_AGENT_REGISTRY)
    )
    if not registered:
        # Refused, so there is no stop line and nothing to send.
        assert handoff.malformed is MalformedHandoff.BLOCKED_ON_BAD_WAKE
        assert handoff.stop_line is None
        return
    stop = handoff.stop_line
    assert stop is not None
    payload = disposition_payload(stop)
    assert payload is not None
    sent = payload["wake"]
    assert _magickit_lookup_wake(frozenset(_MAGICKIT_AGENT_REGISTRY), sent) == sent


def _all_spelling_vectors() -> list[tuple[str, str]]:
    """ADR-11 vectors usable as a wake: no whitespace (a wake is one token), a non-empty key, and
    not a reserved token (MALFORMED by B-5 before any lookup)."""
    data = json.loads(_VECTORS.read_text(encoding="utf-8"))
    return [
        (raw, key)
        for raw, key in data["normalize"]
        if raw
        and not any(ch.isspace() for ch in raw)
        and key
        and key not in (HUMAN_TOKEN, NONE_TOKEN)
    ]


def _next_carries(raw: str) -> bool:
    """Can ``raw`` be written as a ``NEXT:`` name at all? The wake is read off ``NEXT: <wake>``."""
    return parse_next_token(f"NEXT: {raw}") == raw


def _spelling_vectors() -> list[tuple[str, str]]:
    return [(raw, key) for raw, key in _all_spelling_vectors() if _next_carries(raw)]


def _spellings_next_cannot_carry() -> list[tuple[str, str]]:
    return [(raw, key) for raw, key in _all_spelling_vectors() if not _next_carries(raw)]


def test_spelling_vectors_are_not_empty() -> None:
    assert _spelling_vectors(), "no usable vectors — the parametrised test would pass vacuously"


@pytest.mark.parametrize(("raw", "key"), _spelling_vectors())
def test_every_spelling_magickit_resolves_by_key_resolves_here(raw: str, key: str) -> None:
    """Registry holding the key spelling only (e.g. ``pr-gate-relay``): magickit finds ``raw``
    through its ADR-11 key, so mindwire must resolve it too, to that same record."""
    registry = frozenset({key})
    assert _magickit_lookup_wake(registry, raw) == key
    stop = resolve_handoff(f"x\n\nBLOCKED-ON: thread T-a\nNEXT: {raw}", _roster([key])).stop_line
    assert stop is not None and stop.status is StopStatus.BLOCKED_ON
    assert stop.wake == key


@pytest.mark.parametrize(("raw", "key"), _spellings_next_cannot_carry())
def test_a_spelling_next_cannot_carry_is_refused_loudly(raw: str, key: str) -> None:
    """The legacy ``wake:\\S+`` took any token; the ``NEXT:`` name grammar does not (``claude.ai``,
    ``Straße``, ``_lead`` …), for a wake exactly as for a plain handoff. magickit would find such
    a spelling by its key, but mindwire never sends it: the wait is refused (a MALFORMED notice,
    ``NEXT: human``) rather than accepted with a wake nobody can resolve. Pinned so the gap is
    seen, not silently dropped from the vectors above."""
    assert _magickit_lookup_wake(frozenset({key}), raw) == key
    handoff = resolve_handoff(f"x\n\nBLOCKED-ON: thread T-a\nNEXT: {raw}", _roster([key]))
    assert handoff.malformed is MalformedHandoff.BLOCKED_ON_BAD_WAKE
    assert handoff.stop_line is None
