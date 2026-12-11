"""Which identities the Conductor may spawn, and which it must hand to a human.

ADR-2026-09-14-21 D-2 / D-3. The 4-layer identity model's fourth layer —
``embodiment`` (稼働形態, ADR-2026-05-29-12) — decides whether a nominated
target can be *started* at all. The conductor's adapters drive one embodiment:
a terminal coding agent. An identity whose embodiment is anything else has no
adapter that could run it, and the ADR forbids writing one for ``web_ai_chat``
(that is ADR-2026-05-31-14's ガワ方式, withdrawn over a ToS conflict).

So the rule this module carries is the ADR's general one, not a Fermi special
case:

    embodiment != terminal_coding_agent  ⟹  do not spawn; stop at the human.

Fermi is the first identity it applies to; Noether (the Claude Duet app's background
monitoring identity, T-noether-duet-background-identity D-1 / D-2, Takahito 承認済み
2026-12-11) is the second, added as a table row with no code change, as this paragraph
intended. Noether is an identity the conductor cannot start automatically — not a person.
A shipped default can be overridden only to another unspawnable value: Fermi may also work
from a terminal session, but that session is driven by a person, never started by this
conductor (ADR-2026-09-14-21 D-2), so
``Fermi = "terminal_coding_agent"`` in the operator table is refused at load
(:func:`normalize_embodiment_table`).

**The vocabulary is Prismind's, not this module's.** ``EMBODIMENT_VALUES``
mirrors ``spirrow_prismind.integrations.memory_client.EMBODIMENT_VALUES`` —
the enum ``upsert_identity`` validates against. Keeping a copy here is
deliberate (mindwire must decide spawnability without a network read) and the
copy is a *subset check only*: nothing here may invent a value Prismind would
reject.

**Silence about an identity is not a claim that it is web-driven.** An identity
the table does not name is treated as spawnable, because the roster — which an
operator writes by hand — is already the statement "these personas are driven
by this daemon". Defaulting the other way would stop every thread on the first
tick after a new persona was added, which is a worse failure than the one this
module prevents.
"""

from __future__ import annotations

from collections.abc import Mapping

from .normalize import normalize_identity_key

__all__ = [
    "DEFAULT_IDENTITY_EMBODIMENT",
    "EMBODIMENT_VALUES",
    "SPAWNABLE_EMBODIMENT",
    "blocked_embodiment",
    "blocked_identities",
    "normalize_embodiment_table",
]

# Mirrors Prismind's enum (see module docstring). ``unknown`` is the value ADR-12 gives an actor
# no name applies to; it is NOT spawnable — "we do not know what runs this" is not a licence to
# start a terminal session under its name.
# ``duet_app`` is the Claude Duet app (T-noether-duet-background-identity D-1 / D-3); it may be
# listed here only once Prismind's enum carries it (the subset rule above).
EMBODIMENT_VALUES: tuple[str, ...] = (
    "web_ai_chat",
    "terminal_coding_agent",
    "duet_app",
    "unknown",
)

SPAWNABLE_EMBODIMENT = "terminal_coding_agent"
"""The one embodiment the conductor's adapters can actually start."""

DEFAULT_IDENTITY_EMBODIMENT: Mapping[str, str] = {
    # ADR-2026-09-14-21: the claude.ai conversational session that posts to the chatroom.
    # independence_class=human, role=可変, embodiment=web_ai_chat, never spawned.
    "Fermi": "web_ai_chat",
    # T-noether-duet-background-identity D-1 / D-2 (Takahito 承認済み 2026-12-11): the Claude Duet
    # app's background monitoring/reading identity. independence_class=main-chain,
    # allowed_roles=[reviewer]; the conductor never spawns it, so ``NEXT: Noether`` stops at the
    # human (an identity that cannot be started automatically, not a person).
    "Noether": "duet_app",
}
"""Shipped defaults, merged under any operator table from ``[conductor.identity_embodiment]``.

Shipped rather than left to configuration because the decision is an ADR, not a deployment
choice: a loop host that forgot the config line would spawn-attempt Fermi (or Noether), which is
precisely what the ADR rules out.
"""


def normalize_embodiment_table(
    raw: Mapping[str, str] | None, *, include_defaults: bool = True
) -> dict[str, str]:
    """Return the identity→embodiment table keyed by ADR-11 partition keys.

    Operator entries win over :data:`DEFAULT_IDENTITY_EMBODIMENT` on the same key, so a
    deployment can correct a shipped default without a release — but only to another
    *unspawnable* value (``web_ai_chat`` / ``duet_app`` / ``unknown``). Keys are normalised on
    the way in, which is what makes ``fermi`` / ``Fermi`` / ``FERMI`` one row rather than three.

    An operator entry that maps a shipped default's key to :data:`SPAWNABLE_EMBODIMENT` raises
    :class:`ValueError` (T-fermi-embodiment-redefinition, Bohr msg-11036 v2, approved by
    Einstein on that thread). A shipped default is an ADR decision, not a deployment choice: Fermi's
    "never spawned" is ADR-2026-09-14-21 D-2, and a terminal session Fermi works in is driven by
    a person, not by this conductor. The check uses the same ADR-11 partition key as the table,
    so ``fermi`` / `` FERMI `` are refused alike, and it applies whether or not
    ``include_defaults`` is set. Pinned by
    ``tests/test_unspawnable_target_stop.py::test_a_shipped_default_cannot_be_made_spawnable``
    and ``::test_the_conductor_refuses_a_spawnable_fermi_override_before_running``.

    An operator key whose partition key contains ``=`` raises :class:`ValueError`
    (T-next-names-unspawnable-identity msg-8707 v0.4 item 2). The key is printed as
    ``blocked_target=<key>`` on the conductor's stop line, and normalisation removes whitespace
    but keeps ``=``; such a name is not an identity under ADR-2026-05-29-11, so the
    misconfiguration fails at startup instead of being patched over at stop time. The shipped
    defaults are not checked here because they cannot contain one (a test pins that).
    """
    shipped = {normalize_identity_key(name) for name in DEFAULT_IDENTITY_EMBODIMENT}
    table: dict[str, str] = {}
    if include_defaults:
        for name, embodiment in DEFAULT_IDENTITY_EMBODIMENT.items():
            table[normalize_identity_key(name)] = embodiment
    for name, embodiment in (raw or {}).items():
        key = normalize_identity_key(name)
        if "=" in key:
            raise ValueError(
                f"[conductor.identity_embodiment] key {name!r} normalises to {key!r}, which "
                "contains '=': an identity name cannot hold '=' (it would break the stop line's "
                "blocked_target= field)"
            )
        if key in shipped and embodiment == SPAWNABLE_EMBODIMENT:
            raise ValueError(
                f"[conductor.identity_embodiment] key {name!r} normalises to {key!r}, a shipped "
                f"default the conductor must never spawn (ADR-2026-09-14-21 D-2); it cannot be "
                f"overridden to {SPAWNABLE_EMBODIMENT!r}"
            )
        if key:
            table[key] = embodiment
    return table


def blocked_embodiment(identity: str, table: Mapping[str, str]) -> str | None:
    """The embodiment blocking ``identity`` from being spawned, or ``None`` if it may be.

    ``None`` is returned both for an identity the table does not name (see the module
    docstring: silence means spawnable) and for one it names as ``terminal_coding_agent``.
    Every other value — including one this module does not recognise — blocks, because an
    embodiment nobody here can interpret is not one any adapter here can run.
    """
    if not identity:
        return None
    embodiment = table.get(normalize_identity_key(identity))
    if embodiment is None or embodiment == SPAWNABLE_EMBODIMENT:
        return None
    return embodiment


def blocked_identities(table: Mapping[str, str]) -> dict[str, str]:
    """Every identity ``table`` blocks from being spawned, as ``{partition key: embodiment}``.

    The decision material PUT's ``spawn_blocked`` map (T-decision-material-carries-spawn-blocked,
    Bohr msg-11446 §1 / msg-11448). It applies :func:`blocked_embodiment` to each key and keeps the
    non-``None`` answers, so the rule (``embodiment != terminal_coding_agent``) has one definition,
    shared with ``Conductor._spawn_blocked``. Agreement with the Conductor is pinned by
    ``tests/test_spawn_blocked_material.py::test_conductor_spawn_blocked_agrees_per_key``.

    ``table`` must come from :func:`normalize_embodiment_table` (the same table the Conductor
    holds), so its keys, and therefore the result's keys, are ADR-11 partition keys. An empty
    result means "nobody in the table is blocked".
    """
    out: dict[str, str] = {}
    for name in table:
        embodiment = blocked_embodiment(name, table)
        if embodiment is not None:
            out[name] = embodiment
    return out
