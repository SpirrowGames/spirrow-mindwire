"""PR-gate attachment stage: switch, over-limit fallback, per-review record, footer.

T-naysayer-reads-the-repo-read-only, PR 1 (msg-15778 ruling, Bohr plan msg-15797). The gate's
pass-1 messages go through :func:`attach_stage` before the call. With
``[naysayer_gating.attach] enabled = false`` (the default) the messages come back unchanged and
the record says ``attach_enabled=false``. With it on, the repo-read rules replace the plain
preamble and the attachment block is appended; when even the prompt with no attachments is over
the Codex limit, the gate falls back to today's messages and records ``attached=no`` with reason
``over_limit``. The driver wiring that builds the :class:`~.attach.Gathered` for a PR head is a
later slice of PR 1.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.gate_input.capacity import flatten_for_lexora
from spirrow_mindwire.naysayer.principles import CODEX_TIER_PROMPT_CHAR_LIMIT, build_preamble
from spirrow_mindwire.naysayer.repo_read import ReceivedRanges

AttachReason = Literal["disabled", "attached", "over_limit", "no_preamble", "gather_failed"]


@dataclass(frozen=True)
class AttachRecord:
    """One line per gate review: what the attachment stage decided for this prompt."""

    pr: str
    head: str
    attach_enabled: bool
    attached: bool
    reason: AttachReason
    attachments: int
    prompt_chars: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    def footer(self) -> str:
        """The gate-post footer line (an HTML comment, like the existing source/attest lines)."""
        return (
            f"<!-- attach: enabled={'yes' if self.attach_enabled else 'no'} · "
            f"attached={'yes' if self.attached else 'no'} · reason={self.reason} · "
            f"spans={self.attachments} · chars={self.prompt_chars} -->"
        )


@dataclass(frozen=True)
class AttachOutcome:
    messages: list[ChatMessage]
    record: AttachRecord


def with_repo_read_rules(base: Sequence[ChatMessage]) -> list[ChatMessage]:
    """Swap the system message's plain preamble for the repo-read one (rules after principles).

    Raises ``ValueError`` when the system message lacks the plain preamble or already carries
    the rules. Pinned by ``tests/test_naysayer_attach_gate.py::test_no_preamble_falls_back``.
    """
    # Imported here: repo_read_verify imports pr_review, which imports this module.
    from spirrow_mindwire.naysayer.repo_read_verify import (
        build_repo_read_preamble,
        load_repo_read_rules,
    )

    plain = build_preamble()
    rules_text, _version = load_repo_read_rules()
    msgs = list(base)
    first = msgs[0] if msgs else None
    if first is None or first.role != "system" or plain not in first.content:
        raise ValueError("system message does not carry the principles preamble")
    if any(rules_text in m.content for m in msgs):
        raise ValueError("baseline already carries the repo-read rules")
    msgs[0] = ChatMessage("system", first.content.replace(plain, build_repo_read_preamble(), 1))
    return msgs


def _with_block(
    base: Sequence[ChatMessage], atts: Sequence[at.Attachment], missing: Sequence[at.NotAttached]
) -> list[ChatMessage]:
    msgs = list(base)
    last = msgs[-1]
    msgs[-1] = ChatMessage(
        last.role, f"{last.content}\n\n{at.render_attachment_block(atts, missing)}"
    )
    return msgs


def attach_stage(
    base: Sequence[ChatMessage],
    *,
    enabled: bool,
    pr: str,
    head: str,
    gathered: at.Gathered | None,
    received: ReceivedRanges | None = None,
    limit: int = CODEX_TIER_PROMPT_CHAR_LIMIT,
) -> AttachOutcome:
    """Return the messages to send and the record of what was decided.

    Disabled: ``base`` unchanged
    (``tests/test_naysayer_attach_gate.py::test_disabled_is_identity``).
    Over the limit even with no attachments: ``base`` unchanged, ``attached=no``,
    ``reason=over_limit`` (``tests/test_naysayer_attach_gate.py::test_over_limit_falls_back``).
    ``gathered is None`` (gathering failed): ``base`` unchanged, ``reason=gather_failed``.
    """
    today = list(base)
    today_chars = len(flatten_for_lexora(today))

    def fallback(reason: AttachReason, is_enabled: bool) -> AttachOutcome:
        return AttachOutcome(
            today, AttachRecord(pr, head, is_enabled, False, reason, 0, today_chars)
        )

    if not enabled:
        return fallback("disabled", False)
    if gathered is None:
        return fallback("gather_failed", True)
    try:
        ruled = with_repo_read_rules(today)
    except ValueError:
        return fallback("no_preamble", True)
    res = at.fit_prompt(
        lambda a, m: _with_block(ruled, a, m), gathered, received=received, limit=limit
    )
    if not res.comparable:
        return fallback("over_limit", True)
    return AttachOutcome(
        res.messages,
        AttachRecord(pr, head, True, True, "attached", len(res.attachments), res.chars),
    )


Gatherer = Callable[[str, str], "at.Gathered | None"]


@dataclass(frozen=True)
class AttachSettings:
    """What the PR-gate driver needs: the switch and how to gather spans for ``(pr, head)``.

    ``gatherer`` is ``None`` until the read-only copy of the PR head is wired; with the switch
    on and no gatherer, every review falls back with ``reason=gather_failed``
    (``tests/test_naysayer_attach_gate.py::test_driver_stage_without_gatherer_falls_back``).
    """

    enabled: bool = False
    gatherer: Gatherer | None = None


def driver_stage(
    settings: AttachSettings, base: Sequence[ChatMessage], *, pr: str, head: str
) -> AttachOutcome:
    """:func:`attach_stage` as the driver calls it; a gatherer that raises counts as failed.

    Pinned by ``tests/test_naysayer_attach_gate.py::test_driver_stage_gatherer_raises``.
    """
    gathered: at.Gathered | None = None
    if settings.enabled and settings.gatherer is not None:
        try:
            gathered = settings.gatherer(pr, head)
        except Exception:  # fail-open to today's prompt: gathering never gates the review
            gathered = None
    return attach_stage(base, enabled=settings.enabled, pr=pr, head=head, gathered=gathered)
