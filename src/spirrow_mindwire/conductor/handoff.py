"""NEXT-handoff parsing + identity→role resolution for the conductor.

The cross-thread relay conductor (``T-cross-thread-relay-conductor`` msg-520 / Tier-C decide
msg-523) drives a single design thread by reading the **last** ``NEXT: <participant>`` line of the
latest message and dispatching that one participant. This module is the pure, side-effect-free
parsing + resolution layer:

- :func:`parse_next_token` extracts the participant token from a message body. The **last**
  ``NEXT:`` line wins (mirroring the PR-review verdict parser, ``naysayer/pr_review.py``), so an
  earlier quoted ``NEXT:`` — e.g. inside a relayed critique — cannot hijack the real, final handoff.
- :func:`resolve_handoff` maps that token to a :class:`Handoff`: a participant role (via the
  operator's identity→role *roster*), the reserved ``human`` (Tier-C stop) / ``none`` (settled)
  sentinels, or :attr:`HandoffKind.ABSENT` when there is no parseable handoff — which the conductor
  routes to a human fallback rather than halting silently (Obj3 / D-4, msg-522).

The NEXT vocabulary is the chatroom **identity / persona name** (e.g. ``Bohr`` / ``Heisenberg`` /
``Einstein`` / ``human``), not the internal role string; the roster is the persona→role map supplied
by config, and the conductor authors each reply under the persona name.

Markdown tolerance is **additive, not subtractive** (msg-1129 §3). Two earlier rounds of this
parser tried to *remove* the decoration an author had written — first at end-of-line, then at word
edges — and both shipped green tests while the real failing shape stayed broken, because "the set
of characters to strip" does not close: add ``**`` and ``**,`` arrives; add that and ``**。``
arrives. So nothing is stripped. Instead each thing we are willing to dispatch is matched by a
pattern that describes *it*:

- **the line** — a handoff line is one where nothing but decoration surrounds the ``NEXT:``
  keyword. "Decoration" is defined negatively-but-closed: :data:`_DECORATION` = **no word
  characters, plus the underscore** (an ordered-list number is the one allowance). That covers
  ``>``, ``#``, ``-``/``*``/``+``, ``**``, ``_``, ``` ` ```, ``|`` table pipes and the ``→`` a real
  handoff used (chatroom ``msg-494``) without enumerating any of them, and it still refuses a line
  of prose that merely mentions ``NEXT:``. Decoration is admitted at all three positions a wrapper
  can close in — ``**NEXT: X**``, ``**NEXT**: X`` and ``**NEXT:** X`` — because a rule that admits
  only some of them is another enumeration wearing a closed rule's clothes.
- **the token** — :data:`_PARTICIPANT_NAME_RE` matches the shape of a participant name, so whatever
  the author put *after* the name — ``**``, ``,``, ``。``, ``— a gloss``, a fullwidth
  parenthetical — is outside the match and therefore falls away for free. Except: when an
  alphanumeric (Unicode included) follows the name directly, or after a run of ``_`` / ``-``, the
  line carries no name at all (``Bohr太郎`` / ``Bohr-太郎`` / ``Bohr_太郎`` resolve to ``None``,
  not to ``Bohr``) — :data:`_NAME_END`.
- **the PR ref** — *not matched here at all*. What counts as a PR reference is owned by
  :func:`~spirrow_mindwire.github.client.parse_pr_ref`, and this module asks it rather than
  re-spelling its grammar. The revision before this one did spell it out a second time, with a
  comment claiming the two "agree by construction"; they already disagreed —
  ``acme/widgets#7abc`` yielded ``acme/widgets#7`` here and ``None`` there (msg-1158 §5). A second
  spelling also silently withholds whatever the owner learns later (an enterprise host, a new
  short-link shape), which is the concrete cost: the gate would keep firing on the owner's *old*
  vocabulary. So the ``pr-review`` route asks the owner and records the owner's answer.

This tolerance is a **transitional bridge**, not a permanent legacy fallback: Layer 3 will add a
structured ``next_participant`` field on the message itself, and when that lands this whole regex
scaffold becomes the compatibility path scheduled for removal, not a coequal parser kept forever.

``tests/data/next_line_corpus.tsv`` pins this against **real** traffic: every distinct
``NEXT:``-bearing line shape in the live ``spirrow-mindwire`` + ``spirrow-voxelworld`` chatrooms,
with its expected resolution. Imagined shapes only close imagined holes (msg-1129 §4).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ..github.client import parse_pr_ref
from ..identity.normalize import normalize_identity_key
from ..naysayer.review_rounds import (
    AUTHOR_DESIGN_RULE,
    AUTHOR_OBJECTION_LINE_RULE,
    AUTHOR_OBJECTION_LINE_RULE_PR,
)
from ..tier_c_admission_gate import (
    ADMIT_LABELS,
    LEGACY_LABEL_MAP,
    RELEASE_CROSS_REPO_LABEL,
    SUBSTANCE_LABELS,
    UNSURE_LABEL,
    require_admitted,
)
from ..value_objects import Role

# A handoff line must stand on its own (``^...$`` with MULTILINE). We take the LAST one so a
# ``NEXT:`` quoted earlier in the body cannot override the author's real, final handoff — the same
# defence as the naysayer verdict parser. That last-wins rule is also what makes the leading
# tolerance below safe: a permissive line rule matches quoted examples more often, and the real
# handoff is the one at the bottom.
#
# The tolerance rule is stated as a CLOSED property rather than a list of Markdown shells: on a
# handoff line everything that is not the keyword, the colon or the token is DECORATION, and
# decoration carries no word meaning. One allowance is carved out for an ordered-list number
# (``1.`` / ``2)``), whose digits are word characters.
#
# ``_DECORATION`` is that property, and it is ``\W`` **plus the underscore**. Python's ``\w``
# counts ``_`` as a word character, so the plain ``[^\w\n]*`` this module shipped in `45b767d`
# could not consume a single character of ``_NEXT: Bohr_`` and the whole match failed — a shape the
# comment right below it advertised as supported, and one the revision before this rewrite had
# actually handled (msg-1148 §5-4: a regression, not a shortfall).
#
# ``\w`` is Unicode-aware here, which is load-bearing: the CJK prose that surrounds most of these
# handoffs counts as word characters, so a Japanese sentence mentioning the keyword is refused for
# the same reason an English one is. Carving out ``_`` does not weaken that — ``_`` is the only
# character moved from "word" to "decoration", and no prose is made of underscores.
_DECORATION = r"(?:[^\w\n]|_)*"

# The same carve-out, stated for the other end of a word. ``\b`` is defined by ``\w``, and ``\w``
# counts ``_`` as a word character — the exact character ``_DECORATION`` just moved to the
# decoration side. So ``\b`` and ``_DECORATION`` disagree about ``_``, and any token this module
# terminates with ``\b`` re-opens the hole the line rule closed: ``NEXT: _pr-review_ <ref>`` found
# no boundary between ``pr-review`` and ``_``, failed to match the sentinel, and fell out as ABSENT
# while ``*pr-review*`` and ``` `pr-review` ``` at the same position routed (msg-1163 §1 / §3).
# One fact — ``_`` is ``\w`` — had by then opened the same hole in three separate places, so the
# boundary is written once, here, with the carve-out already applied: "not followed by an
# alphanumeric". Unicode-aware like ``\w``, so ``pr-reviewing`` and ``pr-reviewあ`` stay refused.
_NOT_WORD_CONTINUATION = r"(?![^\W_])"

# Decoration is admitted at every position where it can occur, because a wrapper's two halves do
# not both land in the same place. There are three, and the previous revision handled only the
# first:
#   1. before the keyword          ``**NEXT: Bohr**``   ``> NEXT: Bohr``   ``→ **NEXT: human**(…)``
#   2. inside the keyword's shell  ``**NEXT**: Bohr``   ``NEXT : Bohr``  (and the fullwidth colon)
#   3. between the colon and token ``**NEXT:** Bohr``   ``` `NEXT:` Bohr ```   ``NEXT:** Bohr**``
# Position 3 is the second axis of the `45b767d` regression and it is NOT the underscore bug: ``*``
# is not a word character, so widening the character class alone leaves ``**NEXT:** Bohr``
# unroutable (msg-1148 §5-5 / msg-1150 §1). Position 3 is owned by the TOKEN patterns below rather
# than by this one, so ``_last_next_raw`` keeps handing both resolution routes the same raw text.
_NEXT_KEYWORD = "NEXT" + _DECORATION + r"[:：]"  # noqa: RUF001 (fullwidth colon intentional)
_NEXT_LINE_RE = re.compile(
    r"^"
    + _DECORATION
    + r"(?:\d+[.)]"
    + _DECORATION
    + r")?"
    + _NEXT_KEYWORD
    + r"\s*(?P<token>\S.*?)\s*$",
    re.MULTILINE,
)

# The participant name: one identifier-shaped word, matched at the head of the token past any
# decoration (position 3 above: the ``**`` of ``**NEXT:** Bohr``, the closing ``` ` ``` of
# ``` `NEXT:` Bohr ```). Separators are allowed only BETWEEN alphanumerics, never at either end —
# which is why the leading ``_`` of ``_NEXT:_ Bohr`` is decoration and the trailing ``_`` of
# ``_NEXT: human_`` falls outside the match, while ``some_bot`` keeps its underscore. Everything
# after the name (``**``, ``,``, ``。``, ``— a gloss``, a fullwidth parenthetical) is not part of
# the pattern either, so no list of trailing characters has to be maintained.
#
# The name has an END, though, and the end is not "wherever the ASCII class stops matching". Left
# to ``re.match``'s prefix semantics, ``NEXT: Bohr太郎`` matched ``Bohr`` and dispatched a real role
# for a name nobody wrote (T-handoff-participant-name-has-no-terminator). ``_NAME_END`` refuses the
# match when an alphanumeric (Unicode included) follows the name directly, OR after a run of ``_`` /
# ``-``: ``Bohr-太郎`` / ``Bohr_太郎`` stop the ASCII name at ``Bohr`` with a separator next, which
# ``_NOT_WORD_CONTINUATION`` alone would let through. The ``[_-]*`` is a lookahead and consumes
# nothing, so the underscore stays decoration — ``_NEXT: human_`` still routes, because nothing
# alphanumeric follows its trailing ``_`` — and the non-ASCII punctuation the gloss shapes rely on
# (a fullwidth parenthesis, ``。``, ``—``) is still a separator. Backtracking cannot revive a
# prefix either: every shorter cut of the name is followed by an alphanumeric or by ``[_-]+`` and
# one, so the result is the whole name or no match.
_NAME_END = r"(?![_-]*[^\W_])"
_PARTICIPANT_NAME_RE = re.compile(
    _DECORATION + r"(?P<name>[A-Za-z0-9]+(?:[_-]+[A-Za-z0-9]+)*)" + _NAME_END
)

# Reserved sentinels (case-insensitive). Not roster participants. Public because they are the
# single source of truth for the NEXT vocabulary shared by the *parser* (below) and the *emission*
# instructions injected into the adapters (:func:`build_handoff_protocol_block`) — the two must use
# the same words, so they read them from here rather than re-spelling the literals.
HUMAN_TOKEN = "human"
NONE_TOKEN = "none"
# ``NEXT: operator`` (T-next-role-name-stands-down-to-human D5 / D4'''): a human has to do work by
# hand, and the author has checked that the work is none of the Tier-C types. It parks exactly like
# ``human`` (``HandoffKind.HUMAN``) but carries :attr:`HumanAsk.OPERATOR_WORK`, so the board can
# show it as operator work rather than as a decision. Not a :class:`~..value_objects.Role`: the
# conductor never spawns an operator, and the role registry's role set is left unchanged (D5).
OPERATOR_TOKEN = "operator"
# D4'-a: the operator form's own keyword, held once. The protocol text, the parser and the
# stand-down notice are all built from it (and from ``TIER_C_CHECK_KEYWORD`` / ``_NONE`` below),
# so what the prompt teaches and what the parser accepts cannot drift apart.
OPERATOR_TASK_KEYWORD = "OPERATOR-TASK"
# T-retire-operator-identity-and-scope-next-fermi (Bohr msg-8874 D1-1, kept through v8 msg-8954):
# the successor of the operator form. ``HUMAN-TASK: <work>`` / ``TIER-C-CHECK: none`` /
# ``NEXT: human`` asks a person for work by hand exactly as ``NEXT: operator`` did: the same
# :func:`_check_operator` checks, the same :attr:`HumanAsk.OPERATOR_WORK`, the same parked lane and
# stop reason (their value strings are notification keys and do not change). Only the spelling of
# the request moves off the retired ``operator`` word and onto ``human``.
HUMAN_TASK_KEYWORD = "HUMAN-TASK"
# D2 (msg-8871, Takahito 2026-11-10): ``NEXT: Fermi`` is valid only on a thread Fermi owns. The
# identity is named here once; the comparison is on ADR-2026-05-29-11 keys.
FERMI_IDENTITY = "Fermi"

# The standing-autonomy ``DELEGATE`` marker that used to live here is gone. It authorised carve-out
# ③ per *thread*, from the most recent human message, and non-stickily — so it had to be re-written
# on every human turn and forgetting it stopped the loop. Authorisation is now per *project* and
# latching, in :mod:`spirrow_mindwire.conductor.control`; there is nothing to parse out of a message
# body for it, which is the point (a marker in a thread is a second source of the same truth).


# The PR-gate sentinel: ``NEXT: pr-review <owner/repo#n>`` fires the Tier B independent naysayer
# review on the named PR (PR-2b-2). Unlike a persona handoff the target is a PR ref, so it is
# resolved before the participant-name match.
PR_REVIEW_TOKEN = "pr-review"
# The sentinel is the word plus an operand: a bare ``NEXT: pr-review`` with nothing after it is not
# a PR-gate directive at all (it falls through to the participant path and out as ABSENT → human).
# Decoration is admitted on BOTH sides of the sentinel word, not just before it: an author who
# italicises the sentinel alone (``NEXT: _pr-review_ <ref>``) is asking for the gate exactly as
# much as one who italicises the whole line, and the emphasis close lands between the word and its
# operand. The terminator is ``_NOT_WORD_CONTINUATION`` rather than ``\b`` for that reason; the
# closing marker is then just leading decoration on the operand, which the payload rule below eats.
_PR_REVIEW_RE = re.compile(
    rf"{_DECORATION}{PR_REVIEW_TOKEN}{_NOT_WORD_CONTINUATION}(?P<rest>.*)", re.IGNORECASE
)
# The operand's PAYLOAD: the operand with this module's own decoration removed from either end.
# This is deliberately not a statement about PR refs — it is the same closed ``_DECORATION``
# property the line rule uses, applied to the one place the ref route needs it.
#
# What it is for is now only the LEADING end. A ref's trailing wrappers are the owner's business
# and it handles them; a ref's *opening* wrapper is not, because ``_`` is a legal character in the
# middle of a repository name and so cannot be skipped by a pattern that has already started
# matching one. Measured against ``parse_pr_ref`` on this head:
#
#     acme/widgets#7**   -> acme/widgets#7      acme/widgets#7.    -> acme/widgets#7
#     acme/widgets#7_    -> acme/widgets#7      _acme/widgets#7    -> None
#
# So ``NEXT: pr-review _acme/widgets#7_`` needs the leading ``_`` gone before the owner is asked;
# with it gone, the owner answers. Trimming cannot reach into a ref: an accepted ref ends in a
# digit and begins with an alphanumeric, and neither is decoration.
_OPERAND_PAYLOAD_RE = re.compile(rf"\A{_DECORATION}(?P<payload>.*?){_DECORATION}\Z")


class HandoffKind(StrEnum):
    """What a parsed ``NEXT:`` directive resolves to."""

    ROLE = "role"  # a roster participant → dispatch that role's adapter
    HUMAN = "human"  # NEXT: human — a Tier-C decision point; the conductor stops
    NONE = "none"  # NEXT: none — the thread is settled; the conductor stops
    PR_REVIEW = "pr_review"  # NEXT: pr-review <owner/repo#n> — fire the Tier B PR-gate (PR-2b-2)
    ABSENT = "absent"  # no parseable NEXT (missing / unknown participant) → human fallback (Obj3)


class HumanAsk(StrEnum):
    """What a ``HandoffKind.HUMAN`` asks the human for, when it is not a decision.

    ``None`` on :attr:`Handoff.human_ask` is the default meaning of a human handoff (a Tier-C
    decision). ``OPERATOR_WORK`` is a validated ``NEXT: operator``: work by hand that the author
    has declared to be outside every Tier-C type (D5 / D4''').
    """

    OPERATOR_WORK = "operator_work"


class OperatorFault(StrEnum):
    """Why a ``NEXT: operator`` was refused (D6''''). Values are the stand-down reason strings.

    Checked in this order, and the first that applies wins, so a contradictory message is always
    reported as the contradiction rather than as a missing line:

    1. ``TIER_C_CONFLICT`` — the message also declares a Tier-C (a ``TIER-C: <type>`` line
       anywhere, :func:`declares_tier_c`).
    2. ``NO_TASK`` — no ``OPERATOR-TASK: <work>`` line two lines above the final ``NEXT:``.
    3. ``NO_TIER_C_CHECK`` — the line directly above the final ``NEXT:`` is not
       ``TIER-C-CHECK: none`` (the same check as guard (i)'s G2, :func:`declares_no_tier_c`).
    """

    TIER_C_CONFLICT = "operator_tier_c_conflict"
    NO_TASK = "identity_operator_no_task"
    NO_TIER_C_CHECK = "operator_no_tier_c_check"


class MismatchReason(StrEnum):
    """Why a Layer-3 field/body reconciliation escalated to ``HandoffKind.HUMAN``.

    This is the split of the overloaded ``field_mismatch`` bool that the merged #184 shipped
    (naysayer msg-1788 "Weakest point" / T-reconcile-field-mismatch-flag-overloaded). Both cases
    make the same **routing** decision — escalate to the human — but their **causes** and
    **remedies** are different, so a programmatic consumer (dashboard / alert / metric) that
    reads only this field cannot conflate them into one number:

    - ``TARGET_DIVERGENCE`` — Layer-3 §3-1 row 5. The field AND the body both resolved to a
      valid target, but the two targets differ. This is a genuine **write-side drift**: two
      places in the same message named different next actors, and the one measuring it wants
      to see this counted (dashboard = "how often does the writer disagree with itself?").
    - ``FIELD_UNRESOLVABLE`` — the field itself resolved to :attr:`HandoffKind.ABSENT`
      (unknown persona, garbage like ``Schrodinger``, empty-after-trim junk that survived
      write-side validation). The remedy is on the **write side**, not the writer's choice.
      A dashboard that mixes this into "target_divergence" is measuring a bug in a different
      component; the write-side validation gap (``NextParticipantUnknownError`` should have
      caught it) is what needs fixing.

    A programmatic consumer reads :attr:`Handoff.mismatch_reason` directly. The WARNING log
    also carries this as ``reason=<name>`` so a human reader gets the same distinction from
    a single log line without having to re-derive it from the raw tokens (which would mean
    duplicating the resolver on the reader side and drifting from this module the moment
    it changes).
    """

    TARGET_DIVERGENCE = "target_divergence"  # both sides resolved, they named different targets
    FIELD_UNRESOLVABLE = "field_unresolvable"  # field value did not resolve to any known target


# ---- C (T-human-terminal-overuse, human GO msg after Einstein ACCEPT msg-891) ---------------- #
# TIER-C: <label> — a **non-blocking measurement tag** the author may place on the line
# immediately above their `NEXT: human`, so the conductor can record what CLASS of Tier-C decision
# each explicit human terminal claims to be about. v1 is a calibrator, not a definition: the
# labels below are the CATEGORIES OBSERVED SO FAR in the 11-turn sample msg-882 counted (a
# release, a merge, a scope grow), rounded up by Bohr's msg-890 §3 enumeration. They will change
# as the sample grows and MUST NOT be read as an authoritative Tier-C ontology.
#
# The measurement is enabled by MEASURING BOTH SIDES: presence is recorded, absence is recorded,
# neither is redirected or rejected. If we blocked on missing labels we would lose the very
# denominator A2's threshold (Bohr msg-890 §2 pre-registration: >20% ∧ ≥3 in a 14-day / 20-turn
# window) needs to fire on — the calibrator would be destroying its own calibration.
#
# `other:<one-line reason>` is a VISIBLE GAP, not an escape hatch. If it dominates the observed
# distribution that is the readable signal that the closed enum below is wrong. Refusing `other:`
# would force silent mis-classification into whichever closed label was closest, and the
# observation would be corrupted at exactly the moment the enum's insufficiency became evident.
#
# Placement rule: `handoff.py`, NOT `obligations.yaml` (human msg §1: "両方 `handoff.py`"). This
# tag is parsed by the conductor's routing, so it lives with the routing — same defence Bohr made
# in msg-890 §1 for placing the revised proposer guidance here rather than in obligations. Adding
# a net-new entry to obligations.yaml is explicitly out of scope for this change.
#
# T-tier-c-admission-gate U2 (Bohr msg-4768 / msg-4776): the enum is no longer defined here. It
# was a second, stale copy of the closed set the admission gate owns (msg-3630 §2.1 — goal /
# cost / irreversible / merge-protected), and the emission guidance below was teaching authors
# the old set while the gate judged them by the new one. :data:`TIER_C_LABELS` is now DERIVED
# from :data:`~spirrow_mindwire.tier_c_admission_gate.ADMIT_LABELS` (sorted, so the prompt text
# is stable). The prose that DEFINES each label, and the stated count, are rendered from
# ``_TIER_C_LABEL_DEFINITIONS`` (below, next to the prompt), whose key set is checked against
# ``ADMIT_LABELS`` at import: a label added to or removed from the gate without a matching
# definition fails the import of this module rather than leaving the prompt teaching the old set.
# (PR #365 review: the first cut hardcoded the four names and the word "four" in the prose.)
#
# The PARSER still accepts the legacy labels (``scope`` / ``billing`` / ``release-cross-repo``)
# and the gate's unsure label. That is measurement, not admission: a legacy label is exactly the
# residual usage the 14-day audit wants to count, and dropping it from the parse would record it
# as ABSENT — the silent mis-classification this block's opening paragraph forbids. Only
# :data:`TIER_C_LABELS` is ever taught to an author.
TIER_C_LABELS: tuple[str, ...] = tuple(sorted(ADMIT_LABELS))
_TIER_C_PARSE_LABELS: tuple[str, ...] = (
    *TIER_C_LABELS,
    *sorted(LEGACY_LABEL_MAP),
    RELEASE_CROSS_REPO_LABEL,
    UNSURE_LABEL,
)
# `other:<reason>` is admitted separately (its reason text is free-form). Enum alternatives are
# joined into a single non-capturing alternation; case is folded on match. Whitespace between
# `other:` and the reason is optional (`other:Foo` and `other: Foo` normalise to the same tag),
# but the reason itself is required — an empty `other:` would defeat the point of naming a novel
# type, so it does not match at all and is recorded as absent.
#
# Whitespace between the ``TIER-C:`` keyword and the label is ALSO optional (`\s*`, not `\s+`):
# `TIER-C:scope` and `TIER-C: scope` normalise to the same tag. Requiring a space here would
# silently misclassify the unspaced form as ABSENT and inflate the "missing label" baseline —
# and because this whole parser is non-blocking by design, the failure would be silent. That is
# the exact shape of corruption the calibration must not admit (Gemini PR-gate critique on #173:
# "silently misclassifying `TIER-C:scope` as an absent tag corrupts the observation data").
# The colon is still required (`TIER-Cscope` does not match) — only the whitespace after it is
# relaxed.
_TIER_C_LABEL_RE = re.compile(
    r"\A\s*TIER-C:\s*"
    r"(?P<label>"
    + "|".join(re.escape(lbl) for lbl in _TIER_C_PARSE_LABELS)
    + r"|other:\s*\S[^\r\n]*?)"
    r"\s*\Z",
    re.IGNORECASE,
)


# ---- STOP: disposition line (T-next-line-carries-who-not-why, Slice 1 — Bohr msg-4718 §1) ---- #
# `NEXT:` says WHO acts next; it cannot say WHY nobody does. `NEXT: none` collapsed four
# situations (msg-2014 §1: done / awaiting a decision / waiting on a condition / forgot to
# nominate). Slice 1 carried the "why" on a sibling line immediately above the final `NEXT: none`;
# the terminal forms below (boundary 2-3) replaced that with lines that say what they mean:
#
#     STOP: done                        <- the final control line
#     BLOCKED-ON: <arm> <ref>           <- a wait: directly above the final `NEXT: <wake>`
#
# Above a legacy `NEXT: none` posted before :data:`NONE_MALFORMED_AFTER`, only `STOP: done` is
# still read (DONE). The legacy park line `STOP: blocked-on <arm>:<operand> wake:<agent>` is no
# longer read: it is MALFORMED like any other STOP line that is not `STOP: done`
# (T-unified-stop-watchdog PR-3; no thread head used it any more). A wait is written only as
# `BLOCKED-ON:`, which the gateway sends as magickit's `disposition` (:mod:`.disposition`) and the
# park-wake tick (:mod:`spirrow_mindwire.park_wake`) wakes when its trigger fires.
#
# The form is FIXED and read strictly (msg-4718 §1-1: "崩れた行は寛容に読まず malformed"). The
# `STOP:` keyword itself is detected loosely (case, leading decoration, whitespace after the
# colon) on purpose: a loosely-written STOP line must land in MALFORMED, where it is visible, and
# never fall through to ABSENT, where it would silently inflate the unclassified baseline — the
# same corruption TIER-C's relaxed keyword guards against. Everything AFTER the keyword must match
# the fixed form exactly.
#
# `human` as a trigger or a wake is MALFORMED (B-5, msg-4716 §2): an agent's only route to stop
# on a human is `NEXT: human`, which is the Decider's entry. `parked(human, human)` is reserved
# for the mechanism's own D-8 ③ fallback and is never read off an author's line.
#
# The trigger arms and wake roles below are shared by the `BLOCKED-ON:` form, park-wake and the
# protocol prompt.
STOP_TRIGGER_ARMS: tuple[str, ...] = ("thread", "pr", "deploy", "queue-empty")

# Slice 3b S3b-2 (Bohr msg-6523 §2 / msg-6525): a wake may name only these roles. A fired park is
# posted by ``park-wake-relay`` (a machine), so a wake naming the implementer always meets guard
# (i) and lands at the human terminal — the same second route from an agent's STOP line to the
# human that B-5 closed for `human`. It is closed the same way, at the same place: such a wake is
# MALFORMED, whoever wrote it (the parser does not know the author, and need not: a person can
# hand to the implementer directly with `NEXT:`). To resume implementation, wake the proposer,
# who checks the scope and hands on. The prompt's sentence is rendered from this tuple, so the
# two cannot disagree.
STOP_WAKE_ROLES: tuple[Role, ...] = (Role.PROPOSER, Role.NAYSAYER)

# Decoration or whitespace BETWEEN the keyword and the colon (`**STOP**: done`, `STOP : done`) is
# also detected (PR-gate #363 finding 1): without it those lines fell through to ABSENT. Detection
# only — a non-empty `gap` makes the line MALFORMED, it is never accepted.
_STOP_KEYWORD_RE = re.compile(
    r"\A[\s*_`>]*(?P<keyword>STOP)(?P<gap>[\s*_`>]*):\s*(?P<rest>.*?)\s*\Z", re.IGNORECASE
)


# ---- Terminal forms (T-done-disposition-auto-close, design v2.4 msg-8185; boundary 2) -------- #
# The Takahito ruling of msg-8171 §A replaces ``NEXT: none`` with forms that say what they mean:
#
#     STOP: done                        <- the final control line; no NEXT line follows it
#     BLOCKED-ON: <arm> <ref>           <- directly above the final NEXT
#     NEXT: <wake>                         (the wake is the participant who acts once <arm> holds)
#
# Boundary 2 shipped the READING side switched off; boundary 3 (Bohr msg-8328 §2 3-A) turned it on
# here, in the same commit in which the relays start writing ``STOP: done`` and the protocol prompt
# starts teaching the forms. ``ACCEPT_NEW_FORMS`` is a module constant, not a per-process config
# value, on purpose: the sweep (head_skip), the conductor, the gateway, the park-wake tick and
# 1b/1c each read a head in their own process, and the design's condition for turning the forms on
# is that every one of those readers accepts them in the SAME deploy (msg-8175 §4). A config key
# could be true in one process and false in another; a constant changes in exactly one reviewed
# commit, and rolling it back is reverting that commit.
#
# With it ``False`` a well-formed new form is MALFORMED (``NEW_FORM_NOT_ACCEPTED``): the conductor
# stops with a notice that ends ``NEXT: human``, so nothing settles silently and no naysayer is
# force-summoned for it (msg-8171 B-1). The tests keep pinning that OFF column through the explicit
# ``accept_new_forms`` argument. ``NEXT: none`` (with or without the legacy ``STOP:`` line above
# it) keeps its meaning only for a message posted before boundary 5
# (:data:`NONE_MALFORMED_AFTER`); from that instant it is MALFORMED.
ACCEPT_NEW_FORMS: bool = True

# Boundary 5 (T-done-disposition-auto-close, Bohr msg-8455 §3 / msg-8556 §3): the instant from
# which a legacy ``NEXT: none`` -- with or without the legacy ``STOP:`` line above it -- is refused
# as MALFORMED (``LEGACY_NONE_AFTER_CUTOFF``) instead of settling. A module constant for the same
# reason as :data:`ACCEPT_NEW_FORMS`: every reader of a head must switch in the same deploy, and a
# constant changes in exactly one reviewed commit.
#
# 5-A shipped the rule with the cutoff ``None``, which applied it nowhere. 5-B (Bohr msg-9235 §3)
# set the instant below -- 2026-11-18 00:00 UTC (09:00 JST) -- after the proposer measured no new
# ``NEXT: none`` from any writer in the 24 h after the manual sessions' documents were switched.
# The value must stay at least 24 h ahead of the moment the daemon starts running the commit that
# carries it: ``head_skip.CACHED_TOKEN_POSTED_AT`` relies on no cached token predating the rule it
# was read under. A merge that cannot meet that moves the value forward, in whole days, first.
# ``None`` still means "no cutoff"; the tests of the pre-cutoff columns set it by name.
#
# Rule (:func:`_after_cutoff`): a message posted at or after the cutoff is refused. A message
# whose posting time is unknown (``None``) or carries no timezone is treated as posted AFTER the
# cutoff, so it is refused with a notice rather than settling silently (D3). That is why every
# reader that routes on, or classifies, a ``NEXT: none`` passes the message's ``posted_at``. A
# message posted before the cutoff is read as LEGACY_NONE under the rules it was written under,
# so history keeps its classification. The new forms (``STOP: done`` / ``BLOCKED-ON:``) and
# ``NEXT: <participant>`` / ``human`` / ``operator`` / ``pr-review`` are never affected.
NONE_MALFORMED_AFTER: datetime | None = datetime(2026, 11, 18, 0, 0, tzinfo=UTC)

# The ``NEXT: operator`` cutoff (T-retire-operator-identity-and-scope-next-fermi, Bohr msg-8935 §1 /
# msg-8941 §1 / msg-8943 §2). The same shape as :data:`NONE_MALFORMED_AFTER` and the same rule
# (:func:`_after_cutoff`): from this instant a ``NEXT: operator`` -- in the body, or only in the
# ``next_participant`` field -- is MALFORMED (:attr:`MalformedHandoff.OPERATOR_RETIRED`) instead
# of operator work; one posted before it is read as it always was, so history keeps its reading.
#
# PR-1 shipped it ``None``, which applied it nowhere. PR-3 (Bohr msg-10484) set the instant below --
# 2026-12-08 00:00 UTC -- after the switch conditions of msg-8935 §1 were measured (msg-10475 /
# msg-10483). As with :data:`NONE_MALFORMED_AFTER`, it must stay at least 24 h after the merge that
# carries it; a merge that cannot meet that moves the value forward first. Only the retired
# ``operator`` word is touched: a ``HUMAN-TASK:`` form or a plain ``NEXT: human`` is never refused
# by it, whatever its posting time.
OPERATOR_MALFORMED_AFTER: datetime | None = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)

BLOCKED_ON_KEYWORD = "BLOCKED-ON"
STOP_DONE = "done"

# ``BLOCKED-ON`` is detected loosely and parsed strictly, for the same reason as ``STOP:`` above:
# a mis-spelled line must land in MALFORMED, where it is noticed, never fall through to a plain
# ``NEXT: <wake>`` that would be dispatched at once — running a wait whose condition could not be
# read is the unsafe direction (msg-8172 §1).
_BLOCKED_ON_KEYWORD_RE = re.compile(
    r"\A[\s*_`>]*(?P<keyword>BLOCKED-ON)(?P<gap>[\s*_`>]*):\s*(?P<rest>.*?)\s*\Z", re.IGNORECASE
)
# ``self`` is the arm msg-8172 §1 planned for D-2' (the implementer's own background job). No job
# record exists for park-wake to observe yet, so a ``self`` park could never wake: it is refused
# with its own reason rather than accepted into a wait nothing ends.
BLOCKED_ON_SELF_ARM = "self"
_BLOCKED_ON_FORM_RE = re.compile(
    r"\A(?P<arm>"
    + "|".join(re.escape(arm) for arm in (*STOP_TRIGGER_ARMS, BLOCKED_ON_SELF_ARM))
    + r") (?P<ref>\S+)\Z"
)

# A line indented four or more columns is an indented code block, not a control line. Applied to
# the two new forms only: the ``NEXT:`` line grammar above (and its corpus) is unchanged.
#
# Slice I (T-done-disposition-auto-close, Bohr msg-8455 §1 I-2): "not a control line" is not the
# same as "ignored" at the two positions a terminal form can occupy. ``NEXT:`` tolerates
# indentation and the terminal forms do not, so an indented terminal form there used to be read
# as if it were absent: ``    STOP: done`` as the final line fell to ABSENT with no notice, and an
# indented ``BLOCKED-ON:`` above the final ``NEXT:`` let that ``NEXT:`` route at once, silently
# dropping the wait. At those two positions an indented line that would be a well-formed terminal
# form once its indentation is removed is refused (``INDENTED_TERMINAL_FORM``). It is never
# accepted after removing the indentation: the author has to write it again. Elsewhere in the body
# an indented form is still an example, and fences are unchanged.
_INDENTED_CODE_RE = re.compile(r"\A(?: {4}|\t| {0,3}\t)")
_HTML_COMMENT_LINE_RE = re.compile(r"\A\s*<!--.*-->\s*\Z")

# Fenced code (CommonMark §4.5, the subset that matters here). An opener is up to three spaces of
# indent and three or more backticks or tildes; a backtick opener's info string may not contain a
# backtick. A closer is up to three spaces, the SAME character at least as many times as the
# opener, and nothing but whitespace after it. An unclosed fence runs to the end of the body.
# Lines inside a fence (both fence lines included) are never control lines (msg-8178 §2 /
# msg-8179 §B): a fenced example of ``STOP: done`` or ``NEXT: Bohr`` is an example.
_FENCE_OPEN_RE = re.compile(r"\A {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)\Z")
_FENCE_CLOSE_RE = re.compile(r"\A {0,3}(?P<fence>`{3,}|~{3,})[ \t]*\Z")


def _fenced_line_starts(body: str) -> frozenset[int]:
    """The start offsets of every line of ``body`` that lies inside a fenced code block.

    The set holds **line-start offsets only**. A caller that holds a position somewhere inside a
    line must normalise it to its line's start (``body.rfind("\\n", 0, pos) + 1``) before the
    membership test; comparing a mid-line position would always miss, and a fenced line would be
    read as a control line. :func:`_control_next_matches` normalises its regex matches, so its
    correctness does not depend on ``_NEXT_LINE_RE`` staying anchored at ``^`` (msg-8210
    advisory / msg-8218 §2b-1). The ``STOP:`` check in :func:`_terminal_form` already holds a
    line start (:func:`_last_meaningful_line` returns one), so it meets the same rule as is.
    """
    fenced: set[int] = set()
    open_char: str | None = None
    open_len = 0
    pos = 0
    for line in body.split("\n"):
        text = line.rstrip("\r")
        if open_char is None:
            opener = _FENCE_OPEN_RE.match(text)
            if opener is not None:
                fence = opener.group("fence")
                if not (fence[0] == "`" and "`" in opener.group("info")):
                    open_char, open_len = fence[0], len(fence)
                    fenced.add(pos)
        else:
            fenced.add(pos)
            closer = _FENCE_CLOSE_RE.match(text)
            if closer is not None:
                fence = closer.group("fence")
                if fence[0] == open_char and len(fence) >= open_len:
                    open_char = None
        pos += len(line) + 1
    return frozenset(fenced)


def _control_next_matches(body: str) -> list[re.Match[str]]:
    """Every ``NEXT:`` line match of ``body`` that is not inside a fenced code block."""
    matches = list(_NEXT_LINE_RE.finditer(body))
    if not matches or ("```" not in body and "~~~" not in body):
        return matches
    fenced = _fenced_line_starts(body)
    # Normalise each match to the start of its line before the membership test: ``fenced`` holds
    # line-start offsets only (see :func:`_fenced_line_starts`).
    return [m for m in matches if body.rfind("\n", 0, m.start()) + 1 not in fenced]


class MalformedHandoff(StrEnum):
    """Why a head written in (or near) the terminal forms was refused. Values are notice reasons.

    Every one of them stops the conductor with a notice that ends ``NEXT: human``
    (``StopReason.MALFORMED_HANDOFF``); none is dispatched and none settles.
    """

    # A well-formed new form while :data:`ACCEPT_NEW_FORMS` is off (msg-8175 Obj-1-2, cut form).
    NEW_FORM_NOT_ACCEPTED = "new_form_not_accepted"
    # The final control line is a ``STOP:`` line that is not exactly ``STOP: done``.
    STOP_NOT_DONE = "stop_not_done"
    # A ``STOP:`` line directly above a final ``NEXT:`` naming a participant: "settled" and "this
    # person acts next" contradict each other (msg-8172 §1).
    STOP_ABOVE_NEXT = "stop_above_next"
    # ``BLOCKED-ON`` was announced but the line is not ``BLOCKED-ON: <arm> <ref>``.
    BLOCKED_ON_MALFORMED = "blocked_on_malformed"
    # ``BLOCKED-ON: self …`` — nothing observes the implementer's own job yet (see above).
    BLOCKED_ON_SELF_UNSUPPORTED = "blocked_on_self_unsupported"
    # The ``NEXT:`` under ``BLOCKED-ON`` is ``pr-review``. ``BLOCKED-ON`` wakes someone once its
    # condition holds, so this would start the PR gate only after the wait resolves; the gate is
    # started now by a lone ``NEXT: pr-review <owner/repo#n>`` (T-relay-accepts-pr-review-as-
    # blocked-on-wait msg-11407 D1). Refused before the roster check, on every arm.
    BLOCKED_ON_PR_REVIEW_WAKE = "blocked_on_pr_review_wake"
    # The ``NEXT:`` under ``BLOCKED-ON`` is not a participant who may be woken: ``human`` /
    # ``none`` / ``operator``, an unknown name, or a role outside :data:`STOP_WAKE_ROLES` (the
    # S3b-2 rule, unchanged; ``pr-review`` has its own reason above).
    BLOCKED_ON_BAD_WAKE = "blocked_on_bad_wake"
    # The structured ``next_participant`` field contradicts the terminal form (msg-8175 §2): a
    # field on a ``STOP: done`` head, or a field naming someone other than the ``BLOCKED-ON`` wake.
    FIELD_CONFLICT = "field_conflict"
    # At a control-line position (the final control line, or directly above the final ``NEXT:``)
    # an indented line that is a well-formed ``STOP: done`` / ``BLOCKED-ON: <arm> <ref>`` once its
    # indentation is removed (Slice I, msg-8455 §1 I-2). Indented code is not a control line, so
    # without this the form was read as absent: a wait was dropped and its wake routed at once.
    INDENTED_TERMINAL_FORM = "indented_terminal_form"
    # A legacy ``NEXT: none`` (with or without the ``STOP:`` line above it) posted at or after
    # :data:`NONE_MALFORMED_AFTER`, or at an unknown time while a cutoff is set (boundary 5,
    # msg-8455 §3). Not a terminal form: :func:`resolve_handoff` sets it on the legacy path, and
    # :func:`none_refused_after_cutoff` is its roster-free reading.
    LEGACY_NONE_AFTER_CUTOFF = "legacy_none_after_cutoff"
    # A ``NEXT: operator`` (body or field) posted at or after :data:`OPERATOR_MALFORMED_AFTER`, or
    # at an unknown time while that cutoff is set. Decided first in :func:`_check_operator`, so it
    # wins over every :class:`OperatorFault`; :func:`operator_refused_after_cutoff` is its
    # roster-free reading.
    OPERATOR_RETIRED = "operator_retired"
    # ``NEXT: Fermi`` (body or field) on a thread whose owner is not Fermi, or whose owner could
    # not be read (msg-8871 D2). Set by :func:`scope_fermi_handoff`, which the conductor applies to
    # the head it routes.
    FERMI_OUTSIDE_OWN_THREAD = "fermi_outside_own_thread"


class StopStatus(StrEnum):
    """What the line above a final ``NEXT: none`` says about why the thread stops.

    ``ABSENT`` is the measurement Slice 1 exists for (msg-4718 §1-2(b)): a ``NEXT: none`` with no
    ``STOP:`` line is the pre-cutover ``unclassified`` denominator. ``DONE`` / ``BLOCKED_ON`` are
    the two accepted forms; together they are "present". ``MALFORMED`` is a line that announced
    itself as ``STOP:`` but did not match the fixed form (including any ``human`` trigger/wake).
    """

    ABSENT = "absent"
    DONE = "done"
    BLOCKED_ON = "blocked_on"
    MALFORMED = "malformed"

    @property
    def presence(self) -> str:
        """The 3-valued presence the log records: ``present`` / ``absent`` / ``malformed``."""
        if self is StopStatus.ABSENT:
            return "absent"
        if self is StopStatus.MALFORMED:
            return "malformed"
        return "present"


@dataclass(frozen=True)
class StopLine:
    """The typed ``STOP:`` disposition parsed off the line above a final ``NEXT: none``.

    ``trigger_arm`` / ``trigger_operand`` / ``wake`` are set only for ``BLOCKED_ON``; ``wake`` is
    the roster's canonical identity. ``raw`` is the stripped line for every status except
    ``ABSENT`` (so a MALFORMED line can be read back from the log). Its consumers (Slice 3) all
    go through :mod:`.disposition`: the gateway's ``disposition``, the conductor's stop line and
    the park-wake tick, so the line has one parser and one reading.
    """

    status: StopStatus
    trigger_arm: str | None = None
    trigger_operand: str | None = None
    wake: str | None = None
    raw: str | None = None
    # ``True`` when the disposition came from a terminal form (``STOP: done`` as the final control
    # line, or ``BLOCKED-ON:`` above ``NEXT: <wake>``) rather than from the line above
    # ``NEXT: none``. Observability only: every consumer reads ``status`` and the trigger fields.
    terminal: bool = False


@dataclass(frozen=True)
class Handoff:
    """The resolved handoff target of a message's final ``NEXT:`` line.

    ``identity`` / ``role`` are set only when ``kind is HandoffKind.ROLE`` (``identity`` is the
    roster's canonical persona name). ``token`` is the participant name parsed (observability),
    ``None`` when no ``NEXT:`` line was found at all.

    On the ``PR_REVIEW`` route ``token`` is the **canonical slug** (``owner/repo#n``) whenever
    :func:`~spirrow_mindwire.github.client.parse_pr_ref` recognised one — including for a PR URL,
    which it normalises. It is *not* the substring the author typed: this module no longer knows
    the shape of a ref, so it cannot report where one started and ended, only what the owner of
    that grammar made of it. When the owner recognised nothing, ``token`` is the raw operand, and
    the conductor's re-validation (``core.py``, same function) fails safe to the human.

    ``tier_c_label`` is the **calibration tag** parsed off the line immediately above the final
    ``NEXT: human`` (C, msg-890 §3): the enum value from :data:`TIER_C_LABELS`, or a raw
    ``other:<reason>`` string, or ``None`` when no such line was written OR the handoff was not
    ``HUMAN``. It is NON-BLOCKING — the conductor records its presence/absence and the turn
    otherwise routes exactly as it would without the tag. This field is a measurement label; it
    is NOT the definition of what Tier-C IS (that stays owned by ADR/Tier-C decides).

    ``mismatch_reason`` records **why** a Layer-3 field/body reconciliation escalated to
    :attr:`HandoffKind.HUMAN` (Bohr msg-179 §3-1 row 5, and the ABSENT-field fail-safe).
    ``None`` on every non-escalated path; otherwise a :class:`MismatchReason` value. The
    two reasons — target divergence vs. an unresolvable field — make the same routing
    decision (escalate that turn to the human, safety valve) but come from different
    causes and take different remedies, so a programmatic consumer reads them apart from
    this field rather than re-deriving the distinction from the raw tokens
    (T-reconcile-field-mismatch-flag-overloaded: PR #184's ``field_mismatch`` bool
    conflated them, forcing any reader to duplicate the resolver to tell them apart).

    ``mismatch_body_token`` carries the body's parsed target (the token the fallback would
    have gone to) so the mismatch event names what the two sides said. It is ``None``
    outside a mismatch escalation. Its cross-field consistency with ``mismatch_reason`` /
    ``token`` is intentionally NOT enforced by the type: the invariant is inherited from
    #184 and left as-is here (the scope of this change is the reason-code split, not the
    surrounding token invariants — see PR body §「非目標」).

    ``author_requested_human`` is ``True`` iff the **author themself** named the human: the
    body's final ``NEXT: human`` or a ``human`` ``next_participant`` field (including a field
    ``human`` the body agrees with or is silent on). It is set in exactly those two resolver
    branches and nowhere else. It exists so a consumer asking "did the author ask for the
    human?" reads a positive fact instead of deriving it from ``mismatch_reason is None`` —
    that negation was correct only while every other ``HUMAN`` producer was a mismatch, and
    would silently turn every future non-mismatch escalation into an author request
    (T-reconcile-field-mismatch-flag-overloaded msg-4861 / msg-4864 U1).

    Because it is a second field describing the cause of a ``HUMAN`` handoff, the combination
    is checked at construction (msg-4864 U1, "不正な組は構築時に落とす"): ``True`` requires
    ``kind is HUMAN`` and ``mismatch_reason is None``, and :meth:`__post_init__` raises
    :class:`ValueError` otherwise. The check is a local guardrail — every ``Handoff`` is built
    in this module — not a substitute for a single sum type (the naysayer reply to msg-4864
    accepted this trade-off over widening :class:`MismatchReason`).

    ``via_role_alias`` is ``True`` when a ``ROLE`` handoff was reached through a role name rather
    than an identity name (D1 / D3): ``NEXT: implementer`` with exactly one implementer on the
    roster. ``role_alias_unresolved`` is ``True`` on an ``ABSENT`` whose token IS a role name but
    whose role has zero or several holders on the roster (``IDENTITY_ROLE_AMBIGUOUS``), so it can
    be told apart from a typo.

    ``human_ask`` / ``operator_task`` are set on a valid ``NEXT: operator`` (kind ``HUMAN``,
    :attr:`HumanAsk.OPERATOR_WORK`, and the text of the ``OPERATOR-TASK:`` line).
    ``operator_fault`` is set, with kind ``ABSENT``, when a ``NEXT: operator`` failed the D6''''
    checks; the conductor stands down on it.

    ``stop_line`` is the ``STOP:`` disposition (T-next-line-carries-who-not-why Slice 1): set to a
    :class:`StopLine` exactly when ``kind is HandoffKind.NONE`` — including ``StopStatus.ABSENT``
    when no such line was written — and ``None`` on every other kind (not measured there). Like
    ``tier_c_label`` it is measurement only: nothing routes differently on it.
    """

    kind: HandoffKind
    identity: str | None = None
    role: Role | None = None
    token: str | None = None
    tier_c_label: str | None = None
    mismatch_reason: MismatchReason | None = None
    mismatch_body_token: str | None = None
    stop_line: StopLine | None = None
    author_requested_human: bool = False
    via_role_alias: bool = False
    role_alias_unresolved: bool = False
    human_ask: HumanAsk | None = None
    operator_task: str | None = None
    operator_fault: OperatorFault | None = None
    # Set, with kind ``ABSENT``, when the head is a refused terminal form
    # (:class:`MalformedHandoff`); the conductor stops on ``StopReason.MALFORMED_HANDOFF`` and
    # posts a notice.
    malformed: MalformedHandoff | None = None

    def __post_init__(self) -> None:
        if not self.author_requested_human:
            return
        if self.kind is not HandoffKind.HUMAN:
            raise ValueError(
                f"author_requested_human=True requires kind=HUMAN, got kind={self.kind.value}"
            )
        if self.mismatch_reason is not None:
            raise ValueError(
                "author_requested_human=True is incompatible with a conductor escalation "
                f"(mismatch_reason={self.mismatch_reason.value})"
            )


def _last_next_raw(body: str) -> str | None:
    """The raw text after the keyword on the **last** ``NEXT:`` line, or ``None`` if there is none.

    Raw really is raw: nothing is removed here. The ``pr-review`` route and the persona route both
    read this same text and each matches its own target out of it, so the two cannot disagree about
    what the author wrote (msg-1074 §4-1 wanted one owner for the token; making both routes read an
    unmodified string is a stronger form of that than making both read the same *edited* string).
    """
    matches = _control_next_matches(body)
    if not matches:
        return None
    return str(matches[-1].group("token")).strip() or None


def _line_above_last_next(body: str) -> str | None:
    """The line immediately above the **last** ``NEXT:`` line, or ``None`` if there is none.

    Shared by the two annotation readers (``TIER-C:`` and ``STOP:``) so both look at exactly the
    same line: n-1 where n is the final ``NEXT:``, no blank-line skipping, no wider window.
    """
    matches = _control_next_matches(body)
    if not matches:
        return None
    last_next_start = matches[-1].start()
    if last_next_start == 0:
        return None
    # The ``^`` of the last NEXT: line sits at ``last_next_start``; the previous line's ``\n``
    # is at ``last_next_start - 1`` (if the file starts at 0, MULTILINE's ``^`` also matches
    # position 0, which we already excluded above).
    prev_line_end = last_next_start - 1  # exclusive of the delimiting \n
    prev_line_start = body.rfind("\n", 0, prev_line_end) + 1  # rfind returns -1 → 0
    return body[prev_line_start:prev_line_end]


def _stop_line_above_last_next(body: str) -> StopLine:
    """Parse the ``STOP:`` disposition on the line above the last ``NEXT:`` (Slice 1, msg-4718 §1).

    Never raises and never returns ``None``: the caller only asks on a ``NEXT: none`` terminal,
    where "no STOP line" is itself the measurement (``StopStatus.ABSENT``). Exactly ``STOP: done``
    is ``DONE``; every other ``STOP:`` line is ``MALFORMED`` -- including the legacy park line
    ``STOP: blocked-on <arm>:<operand> wake:<agent>``, which is no longer read
    (T-unified-stop-watchdog PR-3). A wait is written as ``BLOCKED-ON: <arm> <ref>`` above
    ``NEXT: <wake>`` (:func:`_terminal_form`), so this never returns ``BLOCKED_ON``.
    """
    line = _line_above_last_next(body)
    if line is None:
        return StopLine(StopStatus.ABSENT)
    keyword = _STOP_KEYWORD_RE.match(line)
    if keyword is None:
        return StopLine(StopStatus.ABSENT)
    raw = line.strip()
    if _is_stop_done(keyword):
        return StopLine(StopStatus.DONE, raw=raw)
    # Detected (so not ABSENT) but not exactly ``STOP: done``: ``stop: done``, ``**STOP**: done``,
    # ``STOP : done`` and the retired ``STOP: blocked-on …`` are MALFORMED.
    return StopLine(StopStatus.MALFORMED, raw=raw)


def _last_meaningful_line(body: str) -> tuple[int, str] | None:
    """``(start offset, text)`` of the last line that is neither blank nor an HTML comment.

    The conductor appends ``<!-- source: … -->`` / ``<!-- attest: … -->`` footers after a reply's
    control line, so those (and blank lines) are skipped (msg-8174 訂正 2). Nothing else is.
    """
    end = len(body)
    while end > 0:
        start = body.rfind("\n", 0, end) + 1
        text = body[start:end].rstrip("\r")
        if text.strip() and not _HTML_COMMENT_LINE_RE.match(text):
            return start, text
        end = start - 1
    return None


def _is_control_candidate(text: str) -> bool:
    """May ``text`` be a terminal-form control line at all? Indented code may not."""
    return _INDENTED_CODE_RE.match(text) is None


def _is_stop_done(stop: re.Match[str]) -> bool:
    """Is a :data:`_STOP_KEYWORD_RE` match exactly ``STOP: done``?"""
    return (
        stop.group("keyword") == "STOP"
        and not stop.group("gap")
        and stop.group("rest") == STOP_DONE
    )


def _dedented(text: str) -> str:
    return text.lstrip(" \t")


def _is_indented_stop_done(text: str) -> bool:
    """Indented code that is a well-formed ``STOP: done`` once its indentation is removed."""
    if _is_control_candidate(text):
        return False
    stop = _STOP_KEYWORD_RE.match(_dedented(text))
    return stop is not None and _is_stop_done(stop)


def _is_indented_blocked_on(text: str) -> bool:
    """Indented code that is a well-formed ``BLOCKED-ON: <arm> <ref>`` once dedented."""
    if _is_control_candidate(text):
        return False
    blocked = _BLOCKED_ON_KEYWORD_RE.match(_dedented(text))
    return (
        blocked is not None
        and blocked.group("keyword") == BLOCKED_ON_KEYWORD
        and not blocked.group("gap")
        and _BLOCKED_ON_FORM_RE.match(blocked.group("rest")) is not None
    )


def _terminal_form(
    body: str, roster: Mapping[str, Role], *, check_roster: bool
) -> StopLine | MalformedHandoff | None:
    """Read the terminal forms of ``body``; ``None`` when it uses neither (the existing grammar).

    - The final control line is a ``STOP:`` line → ``STOP: done`` is DONE, anything else is
      :attr:`MalformedHandoff.STOP_NOT_DONE`. The line must be the last meaningful line
      (:func:`_last_meaningful_line`), outside any fence and not indented code.
    - At either position, an indented line that is a well-formed form once dedented is
      :attr:`MalformedHandoff.INDENTED_TERMINAL_FORM` (Slice I) — never accepted, never ignored.
    - Otherwise the line directly above the final ``NEXT:`` is looked at (the same n-1 rule as
      ``TIER-C:`` / legacy ``STOP:``): a ``BLOCKED-ON:`` line makes the ``NEXT:`` its wake; a
      ``STOP:`` line above a ``NEXT:`` naming a participant is a contradiction. A ``STOP:`` line
      above a reserved word (``none`` — the existing form, read by
      :func:`_stop_line_above_last_next` — or ``human``) keeps its pre-change reading.

    ``check_roster=False`` is the sweep's reading: head_skip has no roster, so the wake is only
    checked to be a participant-shaped name that is not a reserved word. Every reader that has a
    roster passes ``True`` and applies the full wake rule.
    """
    last = _last_meaningful_line(body)
    if last is not None:
        start, text = last
        stop = _STOP_KEYWORD_RE.match(text) if _is_control_candidate(text) else None
        indented = stop is None and _is_indented_stop_done(text)
        if (stop is not None or indented) and not (
            ("```" in body or "~~~" in body) and start in _fenced_line_starts(body)
        ):
            if stop is None:
                return MalformedHandoff.INDENTED_TERMINAL_FORM
            if _is_stop_done(stop):
                return StopLine(StopStatus.DONE, raw=text.strip(), terminal=True)
            return MalformedHandoff.STOP_NOT_DONE
    raw_next = _last_next_raw(body)
    if raw_next is None:
        return None
    above = _line_above_last_next(body)
    if above is None:
        return None
    if not _is_control_candidate(above):
        # Whether or not the ``NEXT:`` below it is indented too (msg-8455 §1, both cells).
        return MalformedHandoff.INDENTED_TERMINAL_FORM if _is_indented_blocked_on(above) else None
    name = _name_from_raw(raw_next)
    blocked = _BLOCKED_ON_KEYWORD_RE.match(above)
    if blocked is None:
        # "Settled, and <participant> acts next" is the contradiction (msg-8172 §1). A ``STOP:``
        # line above a reserved word keeps its pre-change reading: above ``none`` it is the
        # existing form, and above ``human`` the Decider entry must stay as it was (msg-4718 §1-3,
        # pinned in test_conductor_stop_line.py).
        if (
            _STOP_KEYWORD_RE.match(above) is not None
            and name is not None
            and _PR_REVIEW_RE.match(raw_next) is None
            and name.casefold() not in (NONE_TOKEN, HUMAN_TOKEN, OPERATOR_TOKEN)
        ):
            return MalformedHandoff.STOP_ABOVE_NEXT
        return None
    if blocked.group("keyword") != BLOCKED_ON_KEYWORD or blocked.group("gap"):
        return MalformedHandoff.BLOCKED_ON_MALFORMED
    form = _BLOCKED_ON_FORM_RE.match(blocked.group("rest"))
    if form is None:
        return MalformedHandoff.BLOCKED_ON_MALFORMED
    if form.group("arm") == BLOCKED_ON_SELF_ARM:
        return MalformedHandoff.BLOCKED_ON_SELF_UNSUPPORTED
    if _PR_REVIEW_RE.match(raw_next) is not None:
        return MalformedHandoff.BLOCKED_ON_PR_REVIEW_WAKE
    if name is None or name.casefold() in (HUMAN_TOKEN, NONE_TOKEN, OPERATOR_TOKEN):
        return MalformedHandoff.BLOCKED_ON_BAD_WAKE
    wake = name
    if check_roster:
        resolved = _wake_lookup(roster, name)
        if resolved is None or resolved[1] not in STOP_WAKE_ROLES:
            return MalformedHandoff.BLOCKED_ON_BAD_WAKE
        wake = resolved[0]
    return StopLine(
        StopStatus.BLOCKED_ON,
        trigger_arm=form.group("arm"),
        trigger_operand=form.group("ref"),
        wake=wake,
        raw=above.strip(),
        terminal=True,
    )


def _accepting(accept_new_forms: bool | None) -> bool:
    """The effective switch: an explicit argument (tests), else :data:`ACCEPT_NEW_FORMS`."""
    return ACCEPT_NEW_FORMS if accept_new_forms is None else accept_new_forms


def _after_cutoff(posted_at: datetime | None, none_malformed_after: datetime | None) -> bool:
    """Is a legacy ``NEXT: none`` posted at ``posted_at`` refused? (the rule at the constant).

    The cutoff is the explicit argument (tests), else :data:`NONE_MALFORMED_AFTER`. No cutoff:
    never. An unknown or timezone-less ``posted_at``: always (the loud side, D3). Otherwise:
    posted at or after the cutoff.
    """
    cutoff = NONE_MALFORMED_AFTER if none_malformed_after is None else none_malformed_after
    return _at_or_after(posted_at, cutoff)


def _operator_after_cutoff(
    posted_at: datetime | None, operator_malformed_after: datetime | None
) -> bool:
    """Is a ``NEXT: operator`` posted at ``posted_at`` retired? The same rule at its own constant.

    The cutoff is the explicit argument (tests), else :data:`OPERATOR_MALFORMED_AFTER`.
    """
    cutoff = (
        OPERATOR_MALFORMED_AFTER if operator_malformed_after is None else operator_malformed_after
    )
    return _at_or_after(posted_at, cutoff)


def _at_or_after(posted_at: datetime | None, cutoff: datetime | None) -> bool:
    """The cutoff rule both constants share: none -> never; unknown / naive time -> always."""
    if cutoff is None:
        return False
    if posted_at is None or posted_at.utcoffset() is None:
        return True
    return posted_at >= cutoff


def posted_at_of(message: Mapping[str, Any]) -> datetime | None:
    """The ``timestamp`` of a chatroom message as a timezone-aware datetime, else ``None``.

    The value a reader passes to :func:`resolve_handoff` as ``posted_at``. A missing, unparseable
    or timezone-less timestamp is ``None``, which the cutoff rule reads as "after the cutoff".
    """
    raw = message.get("timestamp")
    if isinstance(raw, datetime):
        return raw if raw.utcoffset() is not None else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.utcoffset() is not None else None


def next_participant_of(message: Mapping[str, Any]) -> str | None:
    """The structured ``next_participant`` envelope field on ``message``, or ``None``.

    Layer 3 (Bohr msg-179 §3): ``next_participant`` is a top-level field on the message shipped
    by ``chatroom_get_thread``. Reads that carry it are routed by the FIELD (with the body's
    ``NEXT:`` line kept only as a lint); reads that do not fall through to body-only resolution.

    An explicitly-null field is treated the same as an absent one, and a non-string or blank
    value is dropped: the JSON contract says "string or null", and a bad downstream must never
    crash the read -- the body's ``NEXT:`` line stays authoritative, which is what the field's
    absence already meant.
    """
    value = message.get("next_participant")
    if isinstance(value, str) and value.strip():
        return value
    return None


def resolve_head_handoff(latest: Mapping[str, Any], roster: Mapping[str, Role]) -> Handoff:
    """Resolve a thread's latest message the way the conductor does, from the message itself.

    One call shared by the conductor's per-round head resolution and ``mindwire turn-eligible``
    (T-conductor-passes-thread-to-session-tools, Bohr msg-12053 Obj-3-3), so the two cannot
    disagree on the two inputs that change the answer beyond the body: the ``next_participant``
    envelope field (:func:`next_participant_of`) and the posting time (:func:`posted_at_of`),
    which decides the ``NEXT: none`` / ``NEXT: operator`` cutoffs. Both are forwarded:
    ``tests/test_turn_eligible_cli.py::test_helper_cutoff_boundary`` and
    ``::test_helper_field_wins_over_body`` pin it.

    The conductor's D2 Fermi scoping (:func:`scope_fermi_handoff`) needs the thread owner and is
    applied by the conductor on top of this result; it is not part of this call.
    """
    return resolve_handoff(
        str(latest.get("content", "")),
        roster,
        next_participant=next_participant_of(latest),
        posted_at=posted_at_of(latest),
        tier_c=latest.get("tier_c"),
        tier_c_msg_id=str(latest.get("msg_id") or ""),
    )


def none_refused_after_cutoff(
    body: str,
    *,
    posted_at: datetime | None,
    none_malformed_after: datetime | None = None,
) -> bool:
    """Is ``body`` a legacy ``NEXT: none`` the cutoff refuses? Roster-free and field-blind.

    The reading the sweep (head_skip) and 1c make without a roster: ``True`` exactly when
    :func:`resolve_handoff` with an empty roster and no field sets
    :attr:`MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF`. Always ``False`` while no cutoff is set.
    """
    if not _after_cutoff(posted_at, none_malformed_after):
        return False
    if terminal_form_view(body) is not TerminalView.LEGACY:
        return False
    token = parse_next_token(body)
    return token is not None and token.casefold() == NONE_TOKEN


def operator_refused_after_cutoff(
    body: str,
    *,
    posted_at: datetime | None,
    operator_malformed_after: datetime | None = None,
) -> bool:
    """Is ``body`` a ``NEXT: operator`` the cutoff retires? Roster-free and field-blind.

    The reading the sweep (head_skip) makes without a roster: ``True`` exactly when
    :func:`resolve_handoff` with an empty roster and no field sets
    :attr:`MalformedHandoff.OPERATOR_RETIRED` -- it asks that function, so the two cannot drift.
    Always ``False`` while no cutoff is set. A field-only ``operator`` has no ``NEXT:`` in its
    body, so the sweep already reads it as UNRESOLVED and launches it.
    """
    if not _operator_after_cutoff(posted_at, operator_malformed_after):
        return False
    resolved = resolve_handoff(
        body, {}, posted_at=posted_at, operator_malformed_after=operator_malformed_after
    )
    return resolved.malformed is MalformedHandoff.OPERATOR_RETIRED


def human_task_refused(body: str) -> bool:
    """Is ``body`` a ``HUMAN-TASK:`` form that :func:`_check_operator` refuses? Roster-free.

    Its ``NEXT:`` token is ``human``, a stop token, so a reader that classified it by the token
    alone would park it silently, and the stand-down notice that says what is wrong would never be
    posted. head_skip reads it as UNRESOLVED instead (LAUNCH), the way it treats a refused
    ``NEXT: operator``.
    """
    if not _human_task_announced(body):
        return False
    return resolve_handoff(body, {}).operator_fault is not None


def scope_fermi_handoff(
    handoff: Handoff,
    *,
    thread_owner: str | None,
    body: str,
    next_participant: str | None,
) -> Handoff:
    """D2 (msg-8871): a handoff to Fermi is valid only on a thread Fermi owns.

    A Fermi request is looked for in three places, so that reconciling the body against the
    structured field cannot hide one (PR #562 gate, finding 1):

    - the resolved target (``identity``, else ``token`` -- the way the spawnability check reads
      it), which catches a body ``NEXT: Fermi`` and a field-only ``next_participant=Fermi``
      (Fermi is not a roster participant, so either resolves with ``Fermi`` only in ``token``);
    - the body's own last ``NEXT:`` name, *before* reconciliation -- Fermi is not on the roster,
      so a body ``NEXT: Fermi`` resolves ``ABSENT`` and any resolvable field (``human``, a
      persona, a ``pr-review``) wins over it quietly. Under a ``human`` field that is worse than
      a lost target: it reads as the author's own request of the human, the silent
      reinterpretation msg-8874 D2 forbids;
    - the field's own name, before reconciliation. A Fermi field over another body target already
      kept ``Fermi`` as the reconciled ``token`` (a ``FIELD_UNRESOLVABLE`` escalation); reading the
      field directly makes that a property of this function, not of :func:`_reconcile`'s choice.

    ``body`` and ``next_participant`` are therefore required: the two raw sides are what the
    message said, and :func:`resolve_handoff`'s answer is only what it made of them. Both are read
    with the resolver's own name reader (:func:`parse_next_token` / :func:`_name_from_raw`), so a
    ``NEXT: fermi (確認)`` gloss reads the same here as there.

    The owner is compared on ADR-2026-05-29-11 keys. An owner that could not be read (``None`` /
    empty) is treated as not Fermi: both outcomes stop at a person, so failing closed costs one
    notice. A handoff that is already refused (malformed, or an operator-form stand-down) keeps
    its own refusal and notice.

    A refused handoff is ``ABSENT`` with :attr:`MalformedHandoff.FERMI_OUTSIDE_OWN_THREAD`, which
    the conductor stops on with the malformed notice -- never silently rewritten to ``NEXT: human``,
    which would hide the author's mistake and misfile the request (msg-8874 D2).
    """
    if handoff.malformed is not None or handoff.operator_fault is not None:
        return handoff
    fermi = normalize_identity_key(FERMI_IDENTITY)
    candidates: list[str | None] = [parse_next_token(body)]
    field_value = next_participant.strip() if next_participant is not None else ""
    if field_value:
        candidates.append(_name_from_raw(field_value))
    if handoff.kind not in (HandoffKind.NONE, HandoffKind.PR_REVIEW):
        candidates.append(handoff.identity or handoff.token)
    if not any(c and normalize_identity_key(c) == fermi for c in candidates):
        return handoff
    if thread_owner and normalize_identity_key(thread_owner) == fermi:
        return handoff
    return Handoff(
        HandoffKind.ABSENT,
        token=handoff.token,
        malformed=MalformedHandoff.FERMI_OUTSIDE_OWN_THREAD,
    )


class TerminalView(StrEnum):
    """What a roster-free reader (the sweep, 1b, 1c) may conclude from a head's terminal form.

    The three values partition every body, and the partition is what keeps a refused form from
    being silent (PR #531 gate msg-8190 / msg-8201): the roster-free view can only be *stricter*
    than the roster's, never laxer, because :func:`_terminal_form` applies the roster check last
    and the field check (:func:`_resolve_terminal`) comes after that. So:

    - ``LEGACY`` — neither form. The roster reader does not see one either; nothing here changes.
    - ``REFUSED`` — every reader with a roster refuses it too (``Handoff.malformed`` is set). The
      sweep must LAUNCH it (never read its ``NEXT:`` token, which may be a stop token such as
      ``none``), so the conductor posts the MALFORMED notice.
    - ``SETTLES`` — accepted without a roster. The sweep parks it; the roster may still refuse it
      (a wake outside ``STOP_WAKE_ROLES``, a contradicting field), and the park-wake tick — the
      roster reader that runs on parked heads — posts the notice for exactly those.

    ∴ a refused form is said by the conductor iff ``REFUSED`` and by the tick iff ``SETTLES``:
    once, by one of the two.
    """

    LEGACY = "legacy"
    REFUSED = "refused"
    SETTLES = "settles"


def terminal_form_view(body: str, *, accept_new_forms: bool | None = None) -> TerminalView:
    """The roster-free :class:`TerminalView` of ``body`` (see there for why it partitions)."""
    form = _terminal_form(body, {}, check_roster=False)
    if form is None:
        return TerminalView.LEGACY
    if isinstance(form, MalformedHandoff) or not _accepting(accept_new_forms):
        return TerminalView.REFUSED
    return TerminalView.SETTLES


def terminal_form_roster_free(body: str) -> StopLine | MalformedHandoff | None:
    """The terminal-form parse of ``body`` as a roster-free reader sees it; ``None`` if neither.

    The same parse :func:`terminal_form_view` makes (``check_roster=False``), returned whole so a
    roster-free reader that needs the disposition itself -- ``done`` vs ``blocked_on`` and the
    trigger arm -- reads it from this module's one parser instead of a second one. The stall
    ledger's head classifier (``stall_ledger.heads``, T-stalled-pr-has-no-detector D-16d-1) is
    that reader. It does not apply :data:`ACCEPT_NEW_FORMS`; a caller that must honour the switch
    asks :func:`terminal_form_view` first.
    """
    return _terminal_form(body, {}, check_roster=False)


def settles_by_terminal_form(body: str, *, accept_new_forms: bool | None = None) -> bool:
    """Does ``body`` stop the loop through an ACCEPTED terminal form? Roster-free (sweep's view).

    The readers that classify a head by its ``NEXT:`` token alone — head_skip Stage 1, 1c's tail
    rule, 1b's settled precheck — ask this first and read a ``True`` as ``none``: an accepted
    ``STOP: done`` or ``BLOCKED-ON`` head stops the loop exactly as ``NEXT: none`` (+ ``STOP:``)
    did. While the forms are off this is always ``False``. A head that is ``False`` here may still
    be a refused form (:func:`refused_by_terminal_form`); a reader that would act on its ``NEXT:``
    token must ask that too, because the token of a refused form can be a stop token.
    """
    return terminal_form_view(body, accept_new_forms=accept_new_forms) is TerminalView.SETTLES


def refused_by_terminal_form(body: str, *, accept_new_forms: bool | None = None) -> bool:
    """Is ``body`` a terminal form that every reader refuses, roster or not? Roster-free.

    ``True`` for a broken form (``BLOCKED-ON: pr a/b#1`` above ``NEXT: none``, a ``STOP:`` that is
    not ``STOP: done``, ...) and, while the forms are off, for a well-formed one. Its ``NEXT:``
    token says nothing: head_skip reads such a head as UNRESOLVED (LAUNCH) so the conductor posts
    the notice, and 1c does not treat it as an idle tail (PR #531 gate msg-8201).
    """
    return terminal_form_view(body, accept_new_forms=accept_new_forms) is TerminalView.REFUSED


_MALFORMED_CAUSES: dict[MalformedHandoff, str] = {
    MalformedHandoff.NEW_FORM_NOT_ACCEPTED: (
        "`STOP: done` / `BLOCKED-ON:` の形はまだ受け付けていません (受け付け側の配備前)。"
    ),
    MalformedHandoff.STOP_NOT_DONE: (
        "最後の制御行が `STOP:` ですが、`STOP: done` ちょうどではありません。"
    ),
    MalformedHandoff.STOP_ABOVE_NEXT: (
        "`STOP:` 行の直下に参加者を指す `NEXT:` があります (決着と次の担当者が矛盾します)。"
    ),
    MalformedHandoff.BLOCKED_ON_MALFORMED: (
        "`BLOCKED-ON:` 行が `BLOCKED-ON: <arm> <ref>` の形ではありません。"
        f"arm は {' / '.join(STOP_TRIGGER_ARMS)} のどれかです。"
    ),
    MalformedHandoff.BLOCKED_ON_SELF_UNSUPPORTED: (
        "`BLOCKED-ON: self` は、まだ終了を観測する仕組みが無いので受け付けていません。"
    ),
    MalformedHandoff.BLOCKED_ON_BAD_WAKE: (
        "`BLOCKED-ON:` の下の `NEXT:` が起こせる参加者ではありません"
        f" ({' / '.join(role.value for role in STOP_WAKE_ROLES)} の role を持つ参加者だけです。"
        "human / none / operator は不可)。"
    ),
    MalformedHandoff.BLOCKED_ON_PR_REVIEW_WAKE: (
        f"`BLOCKED-ON:` の下の `NEXT:` に `{PR_REVIEW_TOKEN}` は書けません。"
        "`BLOCKED-ON:` は、条件が成り立った後に参加者を起こすための形です。"
        f"PR gate を今すぐ起動するには、`BLOCKED-ON:` 行を消し、最後の行を単独の "
        f"`NEXT: {PR_REVIEW_TOKEN} <owner/repo#n>` にしてください。"
    ),
    MalformedHandoff.FIELD_CONFLICT: (
        "構造化フィールド `next_participant` が本文の決着・待ちの形と食い違っています。"
    ),
    MalformedHandoff.INDENTED_TERMINAL_FORM: (
        "`STOP: done` / `BLOCKED-ON:` 行が字下げされています。字下げした行はコードとして読まれ、"
        "制御行になりません。字下げせず、行頭から書いて投稿し直してください。"
    ),
    MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF: (
        f"`NEXT: {NONE_TOKEN}` は廃止され、もう受け付けていません"
        "(上に旧 `STOP:` 行があっても同じです)。"
    ),
    MalformedHandoff.OPERATOR_RETIRED: (
        f"`NEXT: {OPERATOR_TOKEN}` は廃止され、もう受け付けていません"
        "(構造化フィールド `next_participant` だけで operator を指した場合も同じです)。"
    ),
    MalformedHandoff.FERMI_OUTSIDE_OWN_THREAD: (
        f"`NEXT: {FERMI_IDENTITY}` は {FERMI_IDENTITY} が起票した (owner の) スレッドでだけ"
        "受け付けます。このスレッドの owner は "
        f"{FERMI_IDENTITY} ではありません (または owner を読めませんでした)。"
    ),
}

# The reasons whose fix is a person's request rather than a settle or a wait: the notice teaches the
# request forms (the human decision, and the HUMAN-TASK form for work by hand) instead of the
# terminal forms. Every other reason keeps the terminal-form fix text below, unchanged.
_MALFORMED_REQUEST_REASONS: frozenset[MalformedHandoff] = frozenset(
    {MalformedHandoff.OPERATOR_RETIRED, MalformedHandoff.FERMI_OUTSIDE_OWN_THREAD}
)


def malformed_notice(reason: MalformedHandoff) -> str:
    """The stand-down notice for a refused terminal form (design v2.4 §1, ``malformed_handoff``).

    Posted by the conductor when it stops on such a head, and by the park-wake tick for a head the
    roster-free sweep parks as settled but the roster refuses (PR #531 gate msg-8190): the conductor
    is never launched on that head, so the tick is the reader that has to say it.

    Says which rule refused the head and how to write it in the forms the conductor reads today.
    The body ends ``NEXT: human`` so head_skip parks the thread on it; its own lines are not a
    terminal form (no ``STOP:`` / ``BLOCKED-ON:`` line at the end or above that ``NEXT:``).

    For a refused request (:data:`_MALFORMED_REQUEST_REASONS`) the fix teaches ``NEXT: human`` for a
    decision and the :data:`HUMAN_TASK_FORM_EXAMPLE` (indented, so it is an example and not a
    control line of the notice) for work by hand.
    """
    if reason in _MALFORMED_REQUEST_REASONS:
        indented = "\n".join(f"    {line}" for line in HUMAN_TASK_FORM_EXAMPLE.splitlines())
        return (
            f"Conductor stand-down — `NEXT:` の宛先を受け付けませんでした\n\n"
            f"理由 (`{reason.value}`): {_MALFORMED_CAUSES[reason]}\n\n"
            f"∴ 誰も spawn せず停止しました。次にやること: 人の判断が要るなら "
            f"`NEXT: {HUMAN_TOKEN}` で、人の手作業 (Tier-C のどの型にも当たらないもの) なら"
            f"次の 3 行で投稿し直してください。\n\n{indented}\n\n"
            f"head が動くまでループは再開しません。\n\n"
            f"NEXT: {HUMAN_TOKEN}"
        )
    return (
        f"Conductor stand-down — 決着・待ちの書き方を受け付けませんでした\n\n"
        f"理由 (`{reason.value}`): {_MALFORMED_CAUSES[reason]}\n\n"
        f"∴ 誰も spawn せず停止しました。次にやること: 次に動く人がいるなら `NEXT: <persona>`、"
        f"決着なら最後の制御行を `STOP: {STOP_DONE}` にして (その後に `NEXT:` 行を書かない)、"
        f"待ちなら `{BLOCKED_ON_KEYWORD}: <arm> <ref>` の直下に `NEXT: <wake>` を置き、"
        f"人の判断が要るなら `NEXT: {HUMAN_TOKEN}` で投稿し直してください。\n\n"
        f"head が動くまでループは再開しません。\n\n"
        f"NEXT: {HUMAN_TOKEN}"
    )


def _tier_c_label_above_last_next(body: str) -> str | None:
    """``TIER-C: <label>`` on the line above the **last** ``NEXT:`` line, or ``None``.

    C (msg-890 §3 / Einstein msg-891 §4): the look-back is limited to line ``n-1`` where line ``n``
    is the final ``NEXT:``. This is deliberately narrow — a broader window (skipping blank lines,
    scanning the whole body) would false-positive on quoted TIER-C: text elsewhere in the reply,
    and the point of this measurement is that BOTH sides (presence AND absence) are recorded
    accurately.

    The label is casefolded to canonical form (``"scope"`` regardless of ``"SCOPE:"`` / ``"Scope:"``
    on the wire) so aggregation is stable. For ``other:<reason>`` the reason text keeps its case,
    but leading whitespace on the reason is trimmed.

    Non-blocking: this function returns ``None`` on any of {no last ``NEXT:``, no preceding line,
    the preceding line does not match the closed enum}. None of those cases changes what
    :func:`resolve_handoff` reports for :attr:`Handoff.kind` — the tag is additive observability
    only.
    """
    prev_line = _line_above_last_next(body)
    if prev_line is None:
        return None
    match = _TIER_C_LABEL_RE.match(prev_line)
    if match is None:
        return None
    return normalise_tier_c_label(match.group("label"))


def normalise_tier_c_label(label: str) -> str:
    """The one normalisation of a ``TIER-C:`` label, shared by :func:`tier_c_label` and the
    structured ``tier_c`` field (``conductor.control_block``), so the two cannot drift.

    Lower-cased; for ``other:<reason>`` the reason keeps its case and loses the leading
    whitespace after the colon.
    """
    lowered = label.lower()
    if lowered.startswith("other:"):
        return "other:" + label[len("other:") :].lstrip()
    return lowered


# ---- D-4' guardrails (T-pr-2b-3-human-identity-delegate, Bohr msg-4856 / msg-4858) ---- #
# Unlike the calibration reader above, these two ARE routing inputs: carve-out ③
# (:func:`spirrow_mindwire.routing.carve_out_iii_admissible`) reads them. The
# measurement path (``Handoff.tier_c_label``) keeps its non-blocking contract; these
# are separate functions so neither side's semantics can leak into the other.
TIER_C_CHECK_KEYWORD = "TIER-C-CHECK"
"""The naysayer's G2 self-declaration keyword (``TIER-C-CHECK: none``)."""
TIER_C_CHECK_NONE = "none"
"""The only value that opens carve-out ③ (G2). Anything else — including a Tier-C label — keeps
it closed."""

_TIER_C_CHECK_RE = re.compile(r"\A\s*TIER-C-CHECK:\s*(?P<value>\S.*?)\s*\Z", re.IGNORECASE)


def declares_tier_c(body: str) -> bool:
    """G1: does ANY line of ``body`` declare a Tier-C (``TIER-C: <label>``, ``other:`` included)?

    Same line grammar as the calibration reader (:data:`_TIER_C_LABEL_RE`, anchored to the whole
    line) but over every line, not only the one above ``NEXT:`` — a declaration anywhere in the
    segment must latch the gate (msg-4858 §2). Prose that merely mentions ``TIER-C: scope``
    mid-sentence does not match; a line-quoted declaration does, which closes the gate: the
    fail-closed direction, undone by one human turn (msg-4858 §3).
    """
    return any(_TIER_C_LABEL_RE.match(line) for line in body.splitlines())


def declares_no_tier_c(body: str) -> bool:
    """G2: is the line directly above the final ``NEXT:`` exactly ``TIER-C-CHECK: none``?

    Strict on purpose — this is the side that OPENS the gate, so it must not be satisfied by a
    quote elsewhere in the body. Keyword case-insensitive, value ``none`` case-insensitive,
    surrounding whitespace ignored; anything else (missing, other value, decorated) is ``False``.
    """
    prev_line = _line_above_last_next(body)
    if prev_line is None:
        return False
    match = _TIER_C_CHECK_RE.match(prev_line)
    return match is not None and match.group("value").casefold() == TIER_C_CHECK_NONE


_OPERATOR_TASK_RE = re.compile(
    r"\A\s*" + re.escape(OPERATOR_TASK_KEYWORD) + r":\s*(?P<task>\S.*?)\s*\Z", re.IGNORECASE
)
_HUMAN_TASK_RE = re.compile(
    r"\A\s*" + re.escape(HUMAN_TASK_KEYWORD) + r":\s*(?P<task>\S.*?)\s*\Z", re.IGNORECASE
)
# Detected loosely, checked strictly (the ``STOP:`` / ``BLOCKED-ON:`` rule): a ``HUMAN-TASK``
# line in either of the two slots above a final ``NEXT: human`` announces the form, and a form that
# was announced but not written correctly is refused with a notice, never read as a plain decision.
_HUMAN_TASK_ANNOUNCE_RE = re.compile(
    r"\A[\s*_`>]*" + re.escape(HUMAN_TASK_KEYWORD) + r"[\s*_`>]*:", re.IGNORECASE
)


def _lines_above_last_next(body: str) -> list[str] | None:
    """The body's lines above the final control ``NEXT:`` (the last one is the line directly
    above it), or ``None`` when there is no ``NEXT:``. The trailing empty element left by the
    newline that ends the line above ``NEXT:`` is dropped."""
    matches = _control_next_matches(body)
    if not matches:
        return None
    return body[: matches[-1].start()].split("\n")[:-1]


def _human_task_announced(body: str) -> bool:
    """Is a ``HUMAN-TASK`` line in one of the two slots directly above the final ``NEXT:``?

    Only meaningful above a ``NEXT: human``; :func:`_resolve_body` asks it on that branch alone.
    The slot two lines up is the template's; the slot directly above is the commonest mistake
    (the ``TIER-C-CHECK: none`` line left out), and it must be refused loudly rather than read as a
    decision.
    """
    lines = _lines_above_last_next(body)
    if not lines:
        return False
    return any(_HUMAN_TASK_ANNOUNCE_RE.match(line) for line in lines[-2:])


def _operator_task_line(body: str) -> str | None:
    """The work on the task line two lines above the final ``NEXT:``, or ``None``.

    The position is the template's (D4''' item 4): the task, then ``TIER-C-CHECK: none``, then the
    ``NEXT:``. The keyword follows the body's final ``NEXT:`` token: ``HUMAN-TASK:`` above
    ``NEXT: human`` (the current form), ``OPERATOR-TASK:`` above ``NEXT: operator`` (the retired
    one). A task line quoted anywhere else in the body does not count, for the same reason the
    ``TIER-C:`` / ``STOP:`` readers look at one fixed line.
    """
    lines = _lines_above_last_next(body)
    if lines is None or len(lines) < 2:
        return None
    token = parse_next_token(body)
    pattern = (
        _HUMAN_TASK_RE
        if token is not None and token.casefold() == HUMAN_TOKEN
        else _OPERATOR_TASK_RE
    )
    match = pattern.match(lines[-2])
    return match.group("task") if match is not None else None


def _check_operator(
    body: str,
    handoff: Handoff,
    *,
    posted_at: datetime | None = None,
    operator_malformed_after: datetime | None = None,
    field_declares: bool = False,
) -> Handoff:
    """D6'''': accept a request for work by hand only in its 3-line form; otherwise stand down.

    **Retirement first** (msg-8941 §2 / msg-8943 §2): when :data:`OPERATOR_MALFORMED_AFTER` (or
    the explicit ``operator_malformed_after``) is set, a handoff whose token is the retired
    ``operator`` word, posted at or after the cutoff or at an unknown time, is MALFORMED
    (:attr:`MalformedHandoff.OPERATOR_RETIRED`) before any of the form checks below. Both callers
    in :func:`resolve_handoff` reach here -- the body form before reconciliation, the field-only
    form after it -- so neither can stand down on ``NO_TASK`` around the retirement. The token
    condition is what keeps the ``HUMAN-TASK:`` form (token ``human``) and a plain ``NEXT: human``
    out of it: both carry or may carry :attr:`HumanAsk.OPERATOR_WORK` too.

    Then the order is fixed (msg-5428): a Tier-C declaration anywhere in the message is checked
    first, so a contradictory message is reported as the contradiction, never as a missing line.
    There is no ``decided <msg-ref>`` form (msg-5425 / msg-5426): an agent cannot claim that a human
    already approved Tier-C work. Tier-C work goes to ``NEXT: human``.
    """
    if (
        handoff.human_ask is HumanAsk.OPERATOR_WORK
        and handoff.token is not None
        and handoff.token.casefold() == OPERATOR_TOKEN
        and _operator_after_cutoff(posted_at, operator_malformed_after)
    ):
        return Handoff(
            HandoffKind.ABSENT, token=handoff.token, malformed=MalformedHandoff.OPERATOR_RETIRED
        )
    task = _operator_task_line(body)
    fault: OperatorFault | None = None
    if declares_tier_c(body) or field_declares:
        # PR-B (msg-12094 §C): the body scan OR a stored ``tier_c`` field that is DECLARED /
        # UNREADABLE (``field_declares``); the body scan is not narrowed (msg-12438 cond. 1).
        fault = OperatorFault.TIER_C_CONFLICT
    elif task is None:
        fault = OperatorFault.NO_TASK
    elif not declares_no_tier_c(body):
        fault = OperatorFault.NO_TIER_C_CHECK
    if fault is not None:
        return Handoff(HandoffKind.ABSENT, token=handoff.token, operator_fault=fault)
    return replace(handoff, operator_task=task)


def _name_from_raw(raw: str) -> str | None:
    """The participant name at the head of a raw NEXT token, or ``None`` if there is not one."""
    match = _PARTICIPANT_NAME_RE.match(raw)
    return match.group("name") if match is not None else None


def parse_next_token(body: str) -> str | None:
    """Return the participant name from the **last** ``NEXT:`` line, or ``None`` if there is none.

    Only the name is returned. The gloss most real handoffs carry after it — a parenthetical
    (ASCII or CJK), an em-dash sentence, a closing ``**`` — is not part of the name pattern and so
    never reaches the caller. This function deliberately takes no roster: ``head_skip`` depends on
    being able to read a token for a persona it has never heard of (fail-open on unknown persona).
    """
    raw = _last_next_raw(body)
    return _name_from_raw(raw) if raw is not None else None


def _field_declares(tier_c: object, msg_id: str = "") -> bool:
    """:func:`.control_block.field_declares`, imported late (control_block imports this module).

    ``msg_id`` names the stored message in the unreadable-field error log.
    """
    if tier_c is None:
        return False
    from .control_block import field_declares

    return field_declares(tier_c, msg_id=msg_id)


def resolve_handoff(
    body: str,
    roster: Mapping[str, Role],
    *,
    next_participant: str | None = None,
    accept_new_forms: bool | None = None,
    posted_at: datetime | None = None,
    none_malformed_after: datetime | None = None,
    operator_malformed_after: datetime | None = None,
    tier_c: object = None,
    tier_c_msg_id: str = "",
) -> Handoff:
    """Parse + resolve the latest ``NEXT:`` directive against the identity→role ``roster``.

    **The stored ``tier_c`` field** (PR-B, msg-12094 §C): ``tier_c`` is the message's stored
    field (``None`` = absent). A ``DECLARED`` / ``UNREADABLE`` field makes the ``HUMAN-TASK:``
    form a ``TIER_C_CONFLICT`` even when the body has no ``TIER-C:`` line; a ``CHECKED_NONE`` or
    absent field changes nothing. Pinned by
    ``tests/test_control_block_pr_b.py::test_human_task_conflict_combinations``.
    ``tier_c_msg_id`` is the stored message's id, used only to name it in the unreadable-field
    error log.

    **The operator cutoff** (``posted_at`` / ``operator_malformed_after``, default
    :data:`OPERATOR_MALFORMED_AFTER`): a ``NEXT: operator`` -- body or field -- is ``ABSENT`` with
    :attr:`MalformedHandoff.OPERATOR_RETIRED` when that cutoff is set and the message was posted at
    or after it, or at an unknown time. Decided in :func:`_check_operator`, ahead of its form
    checks. With no cutoff (PR-1 ships ``None``) nothing changes.

    **The ``HUMAN-TASK:`` form**: a final ``NEXT: human`` with a ``HUMAN-TASK`` line in one of the
    two slots above it resolves to ``HUMAN`` with :attr:`HumanAsk.OPERATOR_WORK` and is checked by
    :func:`_check_operator` exactly as the retired operator form was.

    **Boundary 5** (``posted_at`` / ``none_malformed_after``, default :data:`NONE_MALFORMED_AFTER`):
    a handoff that would resolve to a legacy ``NONE`` -- a body or field ``none``, outside the
    terminal forms -- is ``ABSENT`` with :attr:`MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF` when a
    cutoff is set and the message was posted at or after it, or at an unknown time
    (:func:`_after_cutoff`). With no cutoff (5-A ships ``None``) nothing changes. Only ``NONE``
    is touched, so a reader that tests for ``ROLE`` / ``HUMAN`` / ``PR_REVIEW`` / an operator
    request gets the same answer with or without ``posted_at``.

    **Terminal forms first** (T-done-disposition-auto-close, design v2.4): when the head is
    written in ``STOP: done`` / ``BLOCKED-ON:`` form (:func:`_terminal_form`), it is resolved by
    :func:`_resolve_terminal` and nothing below applies. Accepted (``accept_new_forms``, default
    :data:`ACCEPT_NEW_FORMS`), it is a ``NONE`` handoff carrying the typed :class:`StopLine`, so
    every consumer of a settled head (the conductor's SETTLED stop, the gateway's
    ``disposition``, the park-wake tick) reads it exactly as it reads ``STOP:`` + ``NEXT: none``.
    Otherwise it is ``ABSENT`` with :attr:`Handoff.malformed` set.

    Resolution order: the ``pr-review <ref>`` PR-gate sentinel (PR-2b-2) first, then the reserved
    ``human`` / ``none`` / ``operator`` sentinels, then the roster (case-insensitive on the
    identity name), then a role name held by exactly one roster identity (D1). A ``NEXT:
    operator`` is then checked against its 3-line form (:func:`_check_operator`). A
    missing ``NEXT:`` line, the empty token, or a non-participant name all resolve to
    :attr:`HandoffKind.ABSENT` — the conductor treats every ABSENT as "route to human" (Obj3 / D-4)
    so a malformed handoff flags a human rather than silently stranding the thread.

    **Layer 3 — the structured ``next_participant`` envelope field (Bohr msg-179 §3):** when the
    caller passes a non-empty ``next_participant``, the field is the source of truth for routing
    and the body's ``NEXT:`` line is used only as a **lint** against it — same resolver, no second
    parser (§3-2). The 5 quadrants of ``(field, body)`` and their outcomes:

    ==============  ==============  ==============================  =========================
    field           body            routing                         side-effect
    ==============  ==============  ==============================  =========================
    None            no NEXT         ABSENT (fallback)                —
    None            NEXT present    follow body (fallback)           —
    present         no NEXT         follow field                     — (**quiet normal path**)
    present         NEXT agrees     follow field                     —
    present         NEXT disagrees  escalate: kind=HUMAN             ``TARGET_DIVERGENCE``
    ==============  ==============  ==============================  =========================

    Row 3 is msg-1438's silent quadrant: a judgement-page decide carries the field but no ``NEXT:``
    in the body, and the fallback resolver returns ABSENT. Without this wiring the consumer sees
    the field-null-and-body-absent case and stops on ``NO_HANDOFF`` even though the field named a
    target — the exact silent 2-day stall this module now closes.

    A field value that itself fails to resolve (unknown persona, empty after trim, non-token
    junk) is treated as an escalation too: the return is ``kind=HUMAN`` with
    ``mismatch_reason=FIELD_UNRESOLVABLE`` so the divergence is loud rather than a silent drop.
    The write side (`chatroom_post_message`) is responsible for rejecting such fields with
    ``NextParticipantUnknownError`` — this read-side treatment is the fail-safe for the case a
    bad field slipped past validation (§3-3's escape hatch is "drop the field and re-send", which
    a mismatch-to-human turn asks the human to do). The two reason codes share the routing
    verdict but not the cause: a programmatic consumer reads :attr:`Handoff.mismatch_reason` to
    tell them apart without duplicating this resolver.
    """
    terminal = _terminal_form(body, roster, check_roster=True)
    if terminal is not None:
        return _resolve_terminal(
            terminal,
            body,
            roster,
            next_participant=next_participant,
            accept_new_forms=_accepting(accept_new_forms),
        )
    body_handoff = _resolve_body(body, roster)
    if body_handoff.human_ask is HumanAsk.OPERATOR_WORK:
        # PR #402 gate (82ec032): a malformed body ``NEXT: operator`` stands down whatever the
        # field says. head_skip reads only the body, so it LAUNCHes every malformed operator head
        # on the promise that the conductor posts a notice that moves the head. If a diverging
        # field turned this into a quiet TARGET_DIVERGENCE park instead, the head would never
        # move and every tick would relaunch the same head. A well-formed body still reconciles
        # against the field as before (head_skip SKIPs it, so a quiet park is safe there).
        checked = _check_operator(
            body,
            body_handoff,
            posted_at=posted_at,
            operator_malformed_after=operator_malformed_after,
            field_declares=_field_declares(tier_c, tier_c_msg_id),
        )
        if checked.operator_fault is not None or checked.malformed is not None:
            return checked
    field_value = next_participant.strip() if next_participant is not None else ""
    if not field_value:
        resolved = body_handoff
    else:
        resolved = _reconcile(_resolve_field(field_value, roster), body_handoff)
    if resolved.human_ask is HumanAsk.OPERATOR_WORK:
        resolved = _check_operator(
            body,
            resolved,
            posted_at=posted_at,
            operator_malformed_after=operator_malformed_after,
            field_declares=_field_declares(tier_c, tier_c_msg_id),
        )
    if resolved.kind is HandoffKind.NONE:
        # STOP: disposition (Slice 1, measurement only). Attached AFTER reconciliation so a
        # field-driven NONE whose body also says `NEXT: none` keeps the body's STOP line instead
        # of being miscounted as ABSENT. A field NONE with no body NEXT: has no line above any
        # NEXT:, which reads as ABSENT — correct: nobody wrote a STOP line.
        if _after_cutoff(posted_at, none_malformed_after):
            # Boundary 5: the legacy settle is retired. Refused like a broken terminal form, so
            # the conductor stops with the MALFORMED notice instead of settling (D3).
            return Handoff(
                HandoffKind.ABSENT,
                token=resolved.token,
                malformed=MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF,
            )
        resolved = replace(resolved, stop_line=_stop_line_above_last_next(body))
    return resolved


def _resolve_terminal(
    terminal: StopLine | MalformedHandoff,
    body: str,
    roster: Mapping[str, Role],
    *,
    next_participant: str | None,
    accept_new_forms: bool,
) -> Handoff:
    """The handoff of a head written in a terminal form (design v2.4 §1 / §2, msg-8175 table).

    Order: a broken form is MALFORMED whatever else holds; a well-formed one is MALFORMED while
    the forms are off; then the structured field is checked against it (a field on ``STOP: done``,
    or one naming someone other than the ``BLOCKED-ON`` wake, is ``FIELD_CONFLICT``). Only then is
    it the ``NONE`` handoff the settled-head consumers read.
    """
    token = parse_next_token(body)
    if isinstance(terminal, MalformedHandoff):
        return Handoff(HandoffKind.ABSENT, token=token, malformed=terminal)
    if not accept_new_forms:
        return Handoff(
            HandoffKind.ABSENT, token=token, malformed=MalformedHandoff.NEW_FORM_NOT_ACCEPTED
        )
    field_value = next_participant.strip() if next_participant is not None else ""
    if field_value:
        field = _resolve_field(field_value, roster)
        agrees = (
            terminal.status is StopStatus.BLOCKED_ON
            and field.kind is HandoffKind.ROLE
            and field.identity == terminal.wake
        )
        if not agrees:
            return Handoff(
                HandoffKind.ABSENT, token=token, malformed=MalformedHandoff.FIELD_CONFLICT
            )
    return Handoff(HandoffKind.NONE, token=token, stop_line=terminal)


def pr_review_target(body: str) -> str | None:
    """The PR slug of ``body``'s last ``NEXT: pr-review <ref>``, or ``None``.

    ``None`` when the last ``NEXT:`` is not the PR-gate sentinel, or its operand is not a PR ref
    :func:`~spirrow_mindwire.github.client.parse_pr_ref` recognises. The same parse
    :func:`_resolve_body` makes (T-advisory-approve-relay-not-resumable PR-2: R6 and the resume
    match the nomination's PR on its full ``owner/repo#number``).
    """
    resolved = _resolve_body(body, {})
    if resolved.kind is not HandoffKind.PR_REVIEW or not resolved.token:
        return None
    ref = parse_pr_ref(resolved.token)
    return ref.slug if ref is not None else None


def _resolve_body(body: str, roster: Mapping[str, Role]) -> Handoff:
    """The body-only resolution — the pre-Layer-3 path, factored out for reuse by the lint."""
    raw = _last_next_raw(body)
    if raw is None:
        return Handoff(HandoffKind.ABSENT)
    sentinel = _PR_REVIEW_RE.match(raw)
    if sentinel is not None and (operand := sentinel.group("rest").strip()):
        # NEXT: pr-review <owner/repo#n>. This module says where the operand starts and where its
        # decoration ends; it does not say what a PR ref is. ``parse_pr_ref`` owns that, is
        # documented to extract one from *free text*, and its answer is recorded verbatim (the
        # canonical slug), so a ref shape only the owner knows arrives here without an edit.
        # An operand the owner does not recognise is still the sentinel (the author asked for a
        # gate) and is carried forward raw; the conductor re-validates with the same function and
        # fails safe to the human rather than firing (Tier B PR #103 round 4).
        payload = _OPERAND_PAYLOAD_RE.match(operand)
        ref = parse_pr_ref(payload.group("payload") if payload is not None else operand)
        return Handoff(HandoffKind.PR_REVIEW, token=ref.slug if ref is not None else operand)
    token = _name_from_raw(raw)
    if token is None:
        return Handoff(HandoffKind.ABSENT, token=raw)
    folded = token.casefold()
    if folded == HUMAN_TOKEN and _human_task_announced(body):
        # The HUMAN-TASK form (msg-8874 D1-1): work by hand, asked of the human. It is the
        # successor of ``NEXT: operator`` and resolves the way that did -- ``OPERATOR_WORK``,
        # checked once after reconciliation by :func:`_check_operator` -- so it parks in the
        # operator-work lane and is not a Tier-C entry: ``author_requested_human`` stays False
        # (the Decider / Tier-C admission read that fact for decisions only) and no
        # ``tier_c_label`` is read (the line above is ``TIER-C-CHECK: none`` by construction).
        return Handoff(HandoffKind.HUMAN, token=token, human_ask=HumanAsk.OPERATOR_WORK)
    if folded == HUMAN_TOKEN:
        # C (msg-890 §3): look 1 line above the final NEXT: for a TIER-C: <label> and attach it
        # as a non-blocking measurement tag. Absence is also observable — Handoff.tier_c_label
        # simply stays None. This is intentionally parsed ONLY on the HUMAN terminal: the ROLE /
        # PR_REVIEW / NONE / ABSENT paths do not carry a Tier-C claim in v1.
        return Handoff(
            HandoffKind.HUMAN,
            token=token,
            tier_c_label=_tier_c_label_above_last_next(body),
            author_requested_human=True,
        )
    if folded == NONE_TOKEN:
        return Handoff(HandoffKind.NONE, token=token)
    if folded == OPERATOR_TOKEN:
        # D5: parks like ``human``. Whether the message is a well-formed operator request is
        # decided once, after reconciliation, by :func:`_check_operator` (D6'''', msg-5428).
        return Handoff(HandoffKind.HUMAN, token=token, human_ask=HumanAsk.OPERATOR_WORK)
    return _resolve_participant(roster, token)


def _resolve_field(field_value: str, roster: Mapping[str, Role]) -> Handoff:
    """Resolve the raw ``next_participant`` field value.

    The field vocabulary is the SAME as the body's — sentinels + persona name — because §3-2
    forbids a second grammar for the lint (that is what makes the mismatch check well-defined:
    "would the fallback resolver have routed differently?"). Concretely, the field admits
    every shape the body's NEXT-token admits:

    - the reserved ``human`` / ``none`` sentinels (case-insensitive),
    - a persona name looked up on the roster (case-insensitive), and
    - the ``pr-review <owner/repo#n>`` PR-gate sentinel (PR-2b-2) — the same word plus operand
      the body path matches, resolved by the same :func:`~parse_pr_ref` owner of the ref grammar.

    The field just skips the ``NEXT:``-line scaffolding: the value IS the decision, so there is
    no keyword to strip off the front. Everything else — sentinel matching, roster lookup,
    ref parsing — is byte-identical to :func:`_resolve_body` so the two sides cannot disagree
    on what a "valid participant" is.

    The write side does NOT share this vocabulary. Magickit's ``chatroom_post_message``
    validator checks only that the value names an identity Prismind knows, and refuses any
    other value with ``NextParticipantUnknownError``; by its owner's decision it knows no
    consumer routing vocabulary — no ``pr-review <ref>`` sentinel, no reserved word (magickit
    ``src/magickit/mcp/tools/chatroom.py``, the comment block citing msg-072 §2 "the vocabulary
    is not shared between owners"; read at magickit commit ``ad8762b5``). So a field of
    ``pr-review <owner/repo#n>`` — or bare ``pr-review`` — is looked up as an identity name and
    refused before the write: a message posted through Magickit cannot carry the PR-gate
    sentinel in the field. The gate is reached through the body's ``NEXT: pr-review <ref>``
    line only (T-gate-identities-unregistered-next-participant-unusable, msg-1633). This
    read-side resolution is the fail-safe for a field value that did not pass through that
    write-time validation (§3-3's escape hatch is "drop the field and re-send", which the
    row-5 escalation asks the human to do).

    For a field that arrives outside Magickit's validation, matching the ``pr-review``
    sentinel here keeps the read side consistent with the body resolver (the PR-gate handoff,
    ADR-19 N-1): without it, a field of ``pr-review acme/widgets#7`` would fall out of
    every branch below, resolve to ABSENT, be seen as a field/body mismatch by
    :func:`_reconcile`, and escalate to the human. So the sentinel is matched here just as it
    is on the body path, using the same ``_PR_REVIEW_RE`` + ``parse_pr_ref`` pair. This is
    not a live write route through Magickit today (see above); the branch is kept because it
    is harmless and pinned by tests.
    """
    sentinel = _PR_REVIEW_RE.match(field_value)
    if sentinel is not None and (operand := sentinel.group("rest").strip()):
        # Same trim + delegate as the body path: this module knows where the operand starts and
        # where its leading decoration ends; ``parse_pr_ref`` owns what a PR ref IS. An operand
        # the owner does not recognise is still the sentinel (the sender asked for a gate) and
        # is carried forward raw; the conductor's re-validation in ``core.py`` (same function)
        # then fails safe to the human rather than firing the gate on an unparseable ref.
        payload = _OPERAND_PAYLOAD_RE.match(operand)
        ref = parse_pr_ref(payload.group("payload") if payload is not None else operand)
        return Handoff(HandoffKind.PR_REVIEW, token=ref.slug if ref is not None else operand)
    token = _name_from_raw(field_value)
    if token is None:
        return Handoff(HandoffKind.ABSENT, token=field_value)
    folded = token.casefold()
    if folded == HUMAN_TOKEN:
        # No tier_c_label on the field route: the calibration tag is a body-only annotation
        # (msg-890 §3 reads it off the line above the NEXT:). A field-driven HUMAN records its
        # class through the mismatch event or through absence, not through a body scan.
        return Handoff(HandoffKind.HUMAN, token=token, author_requested_human=True)
    if folded == NONE_TOKEN:
        return Handoff(HandoffKind.NONE, token=token)
    if folded == OPERATOR_TOKEN:
        # Same token, same meaning as the body route; the 3-line form is checked against the
        # body after reconciliation. A field-only ``operator`` (body has no NEXT:) takes
        # :func:`_reconcile` row 3 (body ABSENT -> field wins), keeps ``OPERATOR_WORK``, and so
        # reaches :func:`_check_operator`, which stands it down with ``NO_TASK`` (no lines above
        # any NEXT:). Pinned by test_field_only_operator_stands_down_with_the_missing_task_reason.
        return Handoff(HandoffKind.HUMAN, token=token, human_ask=HumanAsk.OPERATOR_WORK)
    return _resolve_participant(roster, token)


def _reconcile(field_handoff: Handoff, body_handoff: Handoff) -> Handoff:
    """Merge a field-derived Handoff with the body-derived Handoff per §3-1 rows 3-5.

    - Body ABSENT ⇒ field wins quietly (row 3: the silent quadrant that stalled msg-1438).
    - Same target on both sides ⇒ field wins quietly (row 4).
    - Different targets ⇒ escalate the turn to the human with
      ``mismatch_reason=TARGET_DIVERGENCE`` (row 5). The body's target is preserved as
      ``mismatch_body_token`` so the caller's event names both sides.
    - Field itself unresolvable ⇒ same escalation, but with
      ``mismatch_reason=FIELD_UNRESOLVABLE`` (a bad field survived write-side validation, or
      was posted by a client that skipped it; making it loud here is the fail-safe).

    T-reconcile-field-mismatch-flag-overloaded (naysayer msg-1788 "Weakest point"): the two
    escalations share the routing verdict (HUMAN) but come from different causes and take
    different remedies. Merging them under a single ``field_mismatch=True`` bool (as PR #184
    shipped) made any programmatic consumer duplicate the resolver to tell them apart — every
    dashboard that counts "target divergence" would silently inflate by every unresolvable-field
    event too. Splitting the reason into :class:`MismatchReason` puts one bit back that the
    branch structure here already had (this function KNOWS which branch it took) but was
    collapsing on the way out.
    """
    if field_handoff.kind is HandoffKind.ABSENT:
        return Handoff(
            HandoffKind.HUMAN,
            token=field_handoff.token,
            mismatch_reason=MismatchReason.FIELD_UNRESOLVABLE,
            mismatch_body_token=body_handoff.token,
        )
    if body_handoff.kind is HandoffKind.ABSENT:
        return field_handoff
    if _is_plain_human(field_handoff) and _is_human_task(body_handoff):
        # A ``human`` field over a body in the HUMAN-TASK form names the same person and asks for
        # the same thing: the field cannot spell the form (it is one word), so the body's reading
        # -- the request for work by hand -- is the one kept.
        return body_handoff
    if _same_target(field_handoff, body_handoff):
        return field_handoff
    return Handoff(
        HandoffKind.HUMAN,
        token=field_handoff.token,
        mismatch_reason=MismatchReason.TARGET_DIVERGENCE,
        mismatch_body_token=body_handoff.token,
    )


def _is_plain_human(handoff: Handoff) -> bool:
    """A ``human`` handoff that asks for a decision (no :attr:`Handoff.human_ask`)."""
    return handoff.kind is HandoffKind.HUMAN and handoff.human_ask is None


def _is_human_task(handoff: Handoff) -> bool:
    """A body handoff in the HUMAN-TASK form: ``OPERATOR_WORK`` under the ``human`` token."""
    return (
        handoff.kind is HandoffKind.HUMAN
        and handoff.human_ask is HumanAsk.OPERATOR_WORK
        and handoff.token is not None
        and handoff.token.casefold() == HUMAN_TOKEN
    )


def _same_target(a: Handoff, b: Handoff) -> bool:
    """Do two Handoffs point at the same actor? Only used to decide "field agrees with body"."""
    if a.kind is not b.kind:
        return False
    if a.kind is HandoffKind.ROLE:
        # identity is the canonical persona name; both went through the same roster lookup so
        # they will be byte-identical when they agree.
        return a.identity == b.identity
    if a.kind is HandoffKind.PR_REVIEW:
        return a.token == b.token
    if a.kind is HandoffKind.HUMAN:
        # ``human`` and ``operator`` both park on the human but ask for different things (D5);
        # a field saying one and a body saying the other is a divergence, not agreement.
        return a.human_ask == b.human_ask
    return True  # NONE — the kind IS the target


# --------------------------------------------------------------------------- #
# Emission side: the NEXT-protocol block injected into the adapter system prompts
# (PR-2b-1). This is the counterpart of resolve_handoff (the parser) and lives in
# the same module so the sentinel vocabulary (HUMAN_TOKEN / NONE_TOKEN + persona
# names) has one source of truth and cannot drift between emit and parse.
# --------------------------------------------------------------------------- #

# PR #365 review (invariant): the per-label prose is data keyed by label, not a hand-written
# sentence, and the count is len(), not the literal word "four". The key set MUST equal
# ``ADMIT_LABELS``; the check runs at import, so the prompt can neither teach a label the gate
# does not admit nor omit one it does. Order follows :data:`TIER_C_LABELS` (sorted), the same
# order the "Allowed labels" line uses.
#
# T-tier-c-six-articles-security-boundary: the six articles (msg-9638). ``goal`` follows the
# reworded article 2 (msg-9652, Bohr msg-9655 §2'); ``cost`` carries the 500-yen threshold
# (human msg-9767); ``security`` (article 6) and ``dispute`` (article 5) are new (msg-9650).
# Article 4 has no label — it is the ``HUMAN-TASK:`` form.
_TIER_C_LABEL_DEFINITIONS: dict[str, str] = {
    "goal": (
        "a spec or policy a human decided — a human / Fermi ruling, an approved ADR, the "
        "product's goal or acceptance criteria — is added, removed or changed. A design the "
        "agents decided themselves (design-doc details, internal formats, check scripts, dev "
        "tools) is not: decide it and record `DECIDED:`"
    ),
    "cost": (
        "money spent changes: a new external service, a new contract or plan change, or a "
        "usage increase you cannot estimate. More usage of a paid service already in use, "
        "estimated under 500 yen a month, is not: decide it and record the estimate and its "
        "basis in `DECIDED:`"
    ),
    "irreversible": (
        "cannot be undone: data deletion, public release, destructive migration, history "
        "rewrite, an external side effect"
    ),
    "security": (
        "the security trust boundary is widened or loosened: a permission or credential's "
        "scope grows, a new secret is introduced, an allow-list or egress entry is added, a "
        "guard goes from fail-closed to fail-open or is disabled; or a secret's exposure you "
        "can point at by location. It needs exactly one line `SECURITY-BASIS: widen <what> "
        "<how far>` or `SECURITY-BASIS: exposure <path:line / commit sha / msg-id>` — the "
        "location, never the secret value. Tightening inside the boundary (a deny added, "
        "redaction adjusted, a permission narrowed) is not: decide it and record "
        "`DECIDED: [security-tighten] ...`"
    ),
    "dispute": (
        "a ruling on an AI-to-AI conflict the participants cannot settle: a design-direction "
        "split between proposer and naysayer that the PR gate cannot decide, or a conflict "
        "outside that pair (implementer vs PR gate, across threads); state the two positions, "
        "one line each"
    ),
}


def _check_label_definitions(
    definitions: dict[str, str],
    admitted: frozenset[str],
    *,
    name: str = "_TIER_C_LABEL_DEFINITIONS",
) -> None:
    """Fail loudly when the prompt's label definitions and the gate's admitted set diverge."""
    if frozenset(definitions) != admitted:
        raise RuntimeError(
            f"handoff.{name} keys {sorted(definitions)} != "
            f"tier_c_admission_gate.ADMIT_LABELS {sorted(admitted)}: define every admitted "
            "label (and only those) before the handoff prompt can teach it"
        )


_check_label_definitions(_TIER_C_LABEL_DEFINITIONS, ADMIT_LABELS)

_NUMBER_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


def _count_word(n: int) -> str:
    return _NUMBER_WORDS[n] if 0 <= n < len(_NUMBER_WORDS) else str(n)


def _render_label_definitions(labels: tuple[str, ...]) -> str:
    parts = [f"`{label}` ({_TIER_C_LABEL_DEFINITIONS[label]})" for label in labels]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


_TIER_C_COUNT_WORD = _count_word(len(TIER_C_LABELS))
_TIER_C_DEFINITIONS_PROSE = _render_label_definitions(TIER_C_LABELS)

# T-naysayer-omits-tierc-label D2'-b (Bohr msg-6656 / msg-6658, endorsed by Einstein msg-6657): the
# naysayer's ``TIER-C-CHECK`` conditions are exactly the Tier-C types, one condition per admitted
# label and named by it — the same key-set check as above runs at import, so the checklist can
# neither ask about something the gate does not admit as Tier-C nor miss a type it does.
#
# T-tier-c-six-articles-security-boundary (Bohr msg-9650 §1.2 / §3): the conditions are keyed by
# the *substance* set (``SUBSTANCE_LABELS``), not the admitted set — ``dispute`` names a process
# state, not what an objection is about, so it is neither a check condition nor in the "a
# Tier-C objection is handed back at most once" list.
_SUBSTANCE_LABELS_SORTED: tuple[str, ...] = tuple(sorted(SUBSTANCE_LABELS))
_NAYSAYER_CHECK_CONDITIONS: dict[str, str] = {
    "goal": (
        "no addition / removal / change to a spec or policy a human decided (ruling, approved "
        "ADR, goal, acceptance criteria)"
    ),
    "cost": (
        "no new external service, contract or plan change, and no usage increase that is not "
        "estimated under 500 yen a month"
    ),
    "irreversible": "nothing irreversible or externally published",
    "security": "no change that widens or loosens a security trust boundary",
}
_check_label_definitions(
    _NAYSAYER_CHECK_CONDITIONS, SUBSTANCE_LABELS, name="_NAYSAYER_CHECK_CONDITIONS"
)
# D6-a (Bohr msg-6684, endorsed by Einstein): the naysayer text names the Tier-C types inline to
# scope the one-hand-back bound to non-Tier-C objections; derived from the gate's set,
# never re-spelled.
_TIER_C_SLASH_LIST = " / ".join(_SUBSTANCE_LABELS_SORTED)
_NAYSAYER_CHECK_PROSE = "; ".join(
    f"{_NAYSAYER_CHECK_CONDITIONS[label]} (`{label}`)" for label in _SUBSTANCE_LABELS_SORTED
)
# Bohr msg-9650 §3 / §1.2: the evidence rule for a security Tier-C, and how ``dispute`` relates
# to the one-hand-back bound. Rendered into the naysayer's protocol text below.
_NAYSAYER_SECURITY_AND_DISPUTE_RULES = (
    " A `security` Tier-C — your own or one you review — needs its `SECURITY-BASIS:` line: an "
    "`exposure` names the location (path:line, commit sha, msg-id), never the value; a `widen` "
    "says what is widened and how far. Do not declare an exposure you cannot locate: tighten "
    "instead (redaction, a deny) and record `DECIDED: [security-tighten] ...`. An objection "
    "whose substance is a Tier-C type keeps the hand-back-once rule and its own label, never "
    "`dispute`. For a non-Tier-C objection the `Unresolved objection:` route below stays the "
    "default; you or the proposer may hand it to the human as `TIER-C: dispute` instead only "
    "when it is a design-direction split the PR gate cannot settle, stating the two positions "
    "one line each."
)

# D4'-a: the one written example of the operator form. The protocol text quotes it, the stand-down
# notices quote it, and a test feeds it through :func:`resolve_handoff` and requires
# ``HumanAsk.OPERATOR_WORK`` — so the example the prompt teaches is, by construction, a form the
# parser accepts. Built from the keyword constants, never re-spelled.
OPERATOR_FORM_EXAMPLE = (
    f"{OPERATOR_TASK_KEYWORD}: <the concrete work, one line>\n"
    f"{TIER_C_CHECK_KEYWORD}: {TIER_C_CHECK_NONE}\n"
    f"NEXT: {OPERATOR_TOKEN}"
)
# The successor form (msg-8874 D1-1). The protocol text and the stand-down notices teach this one;
# OPERATOR_FORM_EXAMPLE above stays as the description of the retired form that is still read
# (history, and new posts until the cutoff). A test feeds this example through
# :func:`resolve_handoff` and requires ``HumanAsk.OPERATOR_WORK``, as for the old one.
HUMAN_TASK_FORM_EXAMPLE = (
    f"{HUMAN_TASK_KEYWORD}: <the concrete work, one line>\n"
    f"{TIER_C_CHECK_KEYWORD}: {TIER_C_CHECK_NONE}\n"
    f"NEXT: {HUMAN_TOKEN}"
)
_HUMAN_TASK_FORM_INDENTED = "\n".join(
    f"    {line}" for line in HUMAN_TASK_FORM_EXAMPLE.splitlines()
)

# T-done-disposition-auto-close boundary 3 (Bohr msg-8328 §2 3-D): the two terminal forms the
# protocol teaches, replacing Slice 3's ``STOP:`` line above ``NEXT: none``. Like
# OPERATOR_FORM_EXAMPLE, a test feeds concrete instances of each through the parser and requires
# DONE / BLOCKED_ON, so the prompt cannot teach a form the parser reads as MALFORMED. Built from the
# keyword constants the parser reads. ``BLOCKED-ON: self`` is deliberately not taught: it is
# refused (``blocked_on_self_unsupported``) until something observes the implementer's own job.
# The prompt embeds them NOT indented (Slice I, msg-8455 §1 I-1): an indented terminal form is
# refused as ``indented_terminal_form``, and an example that looks indented invites a reply that
# copies the indentation (PR-gate advisory msg-8443). ``OPERATOR_FORM_EXAMPLE`` stays indented:
# the ``NEXT:`` grammar tolerates indentation, so copying it there is harmless. Because an example
# at column 0 closes any Markdown list around it, the two forms are flat paragraphs, not list
# items, and the prose after each example is not indented either: otherwise it would render as a
# root-level indented code block (PR-gate msg-8461).
STOP_DONE_EXAMPLE = f"STOP: {STOP_DONE}"
BLOCKED_ON_EXAMPLE = f"{BLOCKED_ON_KEYWORD}: <arm> <ref>\nNEXT: <wake>"
STOP_FORM_EXAMPLES: tuple[str, ...] = (STOP_DONE_EXAMPLE, BLOCKED_ON_EXAMPLE)
#: What each trigger arm waits for, in the words the prompt uses. Keyed in
#: :data:`STOP_TRIGGER_ARMS` order and checked against it at import, so an arm added to the parser
#: without a sentence here fails the import instead of being accepted but never taught.
_STOP_TRIGGER_MEANINGS: dict[str, str] = {
    "thread": "`thread <thread-id>` or `thread <project>/<thread-id>` (that thread is resolved)",
    # T-fix-push-never-regates D4: the arm wakes on merge / close only, never on a new head.
    "pr": (
        "`pr <owner/repo#n>` (that pull request is merged or closed; a new push does not wake "
        f"it, so after pushing a fix hand to `{PR_REVIEW_TOKEN} <owner/repo#n>` instead)"
    ),
    "deploy": (
        "`deploy <request_id>` (that deploy request has succeeded, failed or been interrupted)"
    ),
    "queue-empty": (
        "`queue-empty <project>` or `queue-empty <project>:<role>` (no open thread of that "
        "project hands to a participant, or to one holding that role)"
    ),
}
if tuple(_STOP_TRIGGER_MEANINGS) != STOP_TRIGGER_ARMS:  # pragma: no cover - import-time guard
    raise RuntimeError(
        f"STOP trigger prose {tuple(_STOP_TRIGGER_MEANINGS)!r} != arms {STOP_TRIGGER_ARMS!r}"
    )
_STOP_TRIGGER_PROSE = "; ".join(_STOP_TRIGGER_MEANINGS[arm] for arm in STOP_TRIGGER_ARMS)

_STOP_WAKE_ROLES_PROSE = " or ".join(role.value for role in STOP_WAKE_ROLES)


def _none_refusal_prose(cutoff: datetime | None) -> str:
    """The sentence of the protocol block that says when a ``NEXT: none`` is refused.

    Built from the cutoff the readers apply (:data:`NONE_MALFORMED_AFTER`), so the prompt cannot
    claim a refusal the conductor does not perform yet (PR-gate msg-9243): before that instant a
    ``NEXT: none`` still settles, and the block says from when it stops doing so. Moving the
    constant moves this sentence with it.
    """
    if cutoff is None:
        return "It will be refused as malformed once its retirement cutoff is set."
    instant = cutoff.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"A message posted at or after {instant} that ends with it is refused as malformed "
        "and the conductor stops."
    )


_NONE_REFUSAL_PROSE = _none_refusal_prose(NONE_MALFORMED_AFTER)

_HANDOFF_PROTOCOL_CORE = f"""\
---
Conductor handoff protocol (REQUIRED)

A conductor drives this thread one turn at a time: after your reply is posted it \
reads the LAST line of your message to decide who acts next. So end EVERY reply \
with exactly one control line, and make it the FINAL line of your reply: either a \
handoff line

    NEXT: <name>

or, when the work this thread exists for is finished, the settle line `STOP: {STOP_DONE}` \
(see below).

`<name>` is either another participant's persona name (spelled exactly as it \
appears as a message author in this thread — the persona name, not a role name: \
write the name of the persona who holds the implementer role here, not \
`implementer`) or one of two reserved words:

  - `NEXT: {HUMAN_TOKEN}` — hand to the human ONLY for a Tier-C decision, or (in the \
three-line form below) for work only a person can do by hand. Tier-C \
is a closed set of {_TIER_C_COUNT_WORD}: {_TIER_C_DEFINITIONS_PROSE}. Anything else is NOT \
Tier-C — decide it yourself and proceed: the implementation approach, whether and how \
to address review findings (advisory or REQUEST_CHANGES), test strategy, naming, \
refactor extent, work order, splitting PRs or threads, approving an internal \
mechanism's design, whether to fix a finding in the current PR or a follow-up \
(fixed rule: fix now; split only if the PR's gate-measured diff would exceed the \
gate's warn threshold — measure with `mindwire pr-diff-size`), and "may I proceed?".
  - `NEXT: {NONE_TOKEN}` — retired: do NOT write it (with or without a `STOP:` line above \
it). {_NONE_REFUSAL_PROSE} Write one of the two forms below instead.

`NEXT: {OPERATOR_TOKEN}` is retired: do NOT write it (it is still read, but will be refused as \
malformed once its retirement cutoff is set). When a \
person has to do work by hand, and that work is none of the Tier-C types defined above, end \
your reply with exactly these three lines instead. It is not a way to ask for a decision. \
Tier-C comes first: if the work is, or could be, any of those types, hand it to \
`{HUMAN_TOKEN}` as a Tier-C decision instead, without the `{HUMAN_TASK_KEYWORD}:` line.

{_HUMAN_TASK_FORM_INDENTED}

A `{HUMAN_TASK_KEYWORD}:` line with no work after it, without \
`{TIER_C_CHECK_KEYWORD}: {TIER_C_CHECK_NONE}` between it and the `NEXT: {HUMAN_TOKEN}`, or in \
a reply that also declares a Tier-C type, is refused and the conductor stops.

When nobody acts next on this thread, say why with one of these two forms:

Finished — the work this thread exists for is done. Make this the final control line \
of your reply and write NO `NEXT:` line after it:

{STOP_DONE_EXAMPLE}

It is recorded as done and waits for its owner to close it.

Waiting — work remains, but it can start only once something happens that the sweep \
can see. Put the `{BLOCKED_ON_KEYWORD}:` line directly above the final `NEXT:` line:

{BLOCKED_ON_EXAMPLE}

`<arm> <ref>` is one of: {_STOP_TRIGGER_PROSE}. Nobody is started now. When it holds, \
the sweep posts a wake message into this thread ending in `NEXT: <wake>`, and the conductor \
routes it exactly as it would route that handoff written now (the same gates apply). \
`<wake>` is a participant of this thread who holds the {_STOP_WAKE_ROLES_PROSE} role — never \
the implementer: to resume implementation, wake the proposer, who checks the scope and hands \
it on. There is no `{HUMAN_TOKEN}` arm or wake, and no `self` arm: a stop that needs a person \
is `NEXT: {HUMAN_TOKEN}`. `{PR_REVIEW_TOKEN}` is never a `<wake>`: to start the PR gate, \
end with `NEXT: {PR_REVIEW_TOKEN} <owner/repo#n>` alone.

Write both forms exactly so: the keyword in capitals, single spaces, nothing else on the \
line, not indented and not inside a code block. A misspelled `STOP:` or \
`{BLOCKED_ON_KEYWORD}:` line is refused and the conductor stops with a notice, and so is \
`STOP: {STOP_DONE}` directly above a `NEXT:` that names a participant (finished and "this \
person acts next" contradict each other).

The control line is part of your verbatim reply, not meta-commentary: write it \
out literally (for example `NEXT: {HUMAN_TOKEN}` or `STOP: {STOP_DONE}`) and put \
nothing after it."""

# U2 (T-tier-c-admission-gate msg-4768): the label list taught to proposer and implementer is the
# admission gate's closed set, rendered from :data:`TIER_C_LABELS` (itself derived from
# ``ADMIT_LABELS``), so the prompt cannot list a label the gate does not admit. ``other:<reason>``
# is no longer taught: msg-3630 §2.2 makes it a non-ticket. The unsure label is the one sanctioned
# way to ask "does this touch the goal?" (msg-3630 §2.1, "迷ったら相談してよい"). The text says
# what the labels ARE and deliberately promises no bounce: the gate's bounce is not wired into
# routing (msg-4768 U1, moved to the Decider threads), so promising one would be a false claim.
_TIER_C_LABEL_GUIDANCE = (
    f"Allowed labels: `{'` / `'.join(TIER_C_LABELS)}` — the {_TIER_C_COUNT_WORD} Tier-C "
    "types above, and nothing else. If you genuinely cannot tell whether a decision touches "
    f"the goal, write `TIER-C: {UNSURE_LABEL}` and say in one line what is unclear. "
    "`other:<reason>` or a missing label is not a Tier-C admission: if none of the "
    f"{_TIER_C_COUNT_WORD} applies, it is not Tier-C, "
    "so decide it yourself and proceed."
    # T-jev-tierc-audit-2026-10-12 F2'' (Bohr msg-6873, endorsed by Einstein msg-6874): written at
    # the end, after the reasoning — never "conclusion first" (Einstein msg-6872) — and moved to
    # the front of the Tier-C Decider's 500-char head by ``decider.hook.head_summary_for``. Its own
    # line, so the ``TIER-C:`` line format (and the label gate parsing it) is untouched.
    f" When you hand to `{HUMAN_TOKEN}`, write `ASK: <what you need the human to decide, in one "
    "line>` on the line directly above the `TIER-C:` line."
    # T-tierc-declaration-structured-field PR-A (Bohr msg-12096 Obj-2-6, worded per Einstein A6):
    # the placement rule the gateway's control-block parser relies on, taught before observation
    # starts (msg-12094 Obj-1-11). It adds no line and changes no existing order or exclusion.
    # The check line is not named: this text reaches the proposer too, whose guidance must never
    # teach the naysayer's proceed declaration (tests/test_d4_guardrails.py::
    # test_naysayer_guidance_teaches_the_check_line); the naysayer's own text already places it.
    " Put only the control lines that apply to your reply (`SECURITY-BASIS:`, `ASK:`, "
    "`TIER-C:`, `HUMAN-TASK:` and the like), keeping their existing order and exclusions "
    "(for example `HUMAN-TASK:` never stands with a `TIER-C:` line), directly above the final "
    "`NEXT:` with no blank line between them."
)

# T-implementer-self-continuation (Bohr msg-7879 / msg-7881): the bounded self-continuation the
# conductor reads with :func:`spirrow_mindwire.conductor.continuation.find_continue_declaration`.
_IMPLEMENTER_CONTINUE_GUIDANCE = (
    "Continuing your own work in the next turn: a turn is cut off at its time budget with "
    "nothing kept. If you expect the work not to fit in one turn, stop at a clean point about "
    "20 minutes after you start, commit AND push what you have, return the clone to the default "
    "branch, and end your reply with these two lines:\n\n"
    "    CONTINUE: <what the next turn does, one line>\n"
    "    NEXT: <your own persona>\n\n"
    "The conductor then starts your next turn on a relay that quotes your CONTINUE line. Only "
    "blank lines and `TIER-C-CHECK:` / `TIER-C:` / `ASK:` lines may stand between `CONTINUE:` and "
    "the final `NEXT:`. The conductor counts the continuations itself (do not number them); past "
    "its cap the work goes back to the proposer to be split. A clone left dirty or with unpushed "
    "commits cancels the continuation. Without a `CONTINUE:` line, a `NEXT:` to yourself is a stop."
)

# ADR-2026-12-06-26: the proposer and the implementer hold the in-process ``mindwire-readonly``
# Magickit tools; the naysayer does not, so this text is added to those two roles' guidance only and
# the naysayer's prompt is unchanged (pinned by tests/test_readonly_server.py).
# The conductor still injects the thread history into each turn; the tools only fill gaps.
READ_TOOLS_GUIDANCE = (
    "Read tools: you have read-only Magickit tools (`mcp__mindwire-readonly__*`): chatroom "
    "threads, messages and events of any project, identity records, tasks, deploy targets / "
    "status / history, service health and the host target list. If a message, a tag, or a "
    "parent, related or other-project thread you need is not in your context, read it yourself "
    "with these tools; never ask a person to repost it. Check read-only facts (deploy status, "
    "service or host state, identity) yourself the same way instead of raising a "
    f"`{HUMAN_TASK_KEYWORD}:`. Keep `{HUMAN_TASK_KEYWORD}:` for operations only a person can do "
    "(an approval, a merge, an irreversible operation, an observation outside this turn), and "
    "hand decisions over as described above. Infrastructure values (hostnames, addresses, "
    "endpoints, host paths, tokens) appear in tool results as placeholders such as `<HOST_1>` or "
    "`<REDACTED>`: do not try to recover them and do not ask for them."
)

_ROLE_HANDOFF_GUIDANCE: dict[Role, str] = {
    # A (T-human-terminal-overuse, human GO msg after Einstein ACCEPT msg-891): after you
    # DISPOSITION the naysayer's objections, hand BACK to the naysayer — not to the human. The
    # naysayer is the one who decides whether the design proceeds; the conductor then either
    # builds it directly (control state `run` + attested proceed → carve-out ③) or routes that
    # `go` to the human (any other state), so this proposer text stays TRUE in every state and
    # never has to be re-conditioned on the loop control state (Bohr msg-890 §1: "proposer は
    # `run` / `supervised` / `hold` のいずれでも同じ振る舞いをすればよく、状態を知る必要がない").
    #
    # The previous text ("a design must clear an independent naysayer review AND a human Tier-C
    # decision before implementation, so … hand to `human`") was not merely a nudge in the wrong
    # direction: with `control=run` it was strictly FALSE (carve-out ③ removes the per-step human
    # Tier-C from that path). Its removal is not a heuristic tune — it is deleting a claim that
    # contradicted the routing code. The independence-preserving property is kept in words too:
    # only the naysayer may advance a design to code (Einstein msg-601 Fix-1); a NEXT: from the
    # proposer to the implementer is structurally redirected by guard (i) in `core.py`.
    Role.PROPOSER: (
        "As the proposer: after you propose or revise a design, hand to the independent naysayer "
        "for a design review (`NEXT: <naysayer persona>`). After you have dispositioned the "
        "naysayer's objections, hand BACK to the naysayer — not to the human. The naysayer "
        "decides whether the design proceeds; the conductor then either builds it directly or "
        "routes that go to the human, depending on this project's loop control state. Do NOT "
        "hand a design straight to the implementer — only the naysayer may advance a design to "
        "code, so that you cannot bypass its objections (the conductor structurally redirects "
        f"such a handoff). Hand to `{HUMAN_TOKEN}` only for a decision that is genuinely Tier-C, "
        "and name the type on the line above your handoff, e.g.:\n\n"
        f"    TIER-C: {require_admitted('goal', where='handoff example')}\n"
        f"    NEXT: {HUMAN_TOKEN}\n\n"
        + _TIER_C_LABEL_GUIDANCE
        + "\n\n"
        + AUTHOR_OBJECTION_LINE_RULE
        + "\n\n"
        + AUTHOR_DESIGN_RULE
        + "\n\n"
        + READ_TOOLS_GUIDANCE
    ),
    # D-3 (T-human-terminal-overuse, Bohr msg-2540 §4 D-3 approved by Einstein msg-2539 Obj-3):
    # implementer receives the same TIER-C: <label> emission guidance the proposer already has (A
    # msg-890 §3 shipped the calibration tag ONLY on the proposer side; the parser reads it on
    # every human-terminal path, so 25/25 implementer human terminals recorded a null label in the
    # 08-24..09-04 window purely because the emitter was never told).
    #
    # SUPERSEDED for the naysayer (T-naysayer-omits-tierc-label, Bohr msg-6654 D1/D3, revised
    # msg-6656, endorsed by Einstein msg-6655 / msg-6657): Obj-3 kept the label guidance away from
    # the naysayer on the premise that an unlabelled naysayer ``NEXT: human`` — "an escalation of a
    # design concern" — still reaches the human. Since ``[tierc_gate] mode = "enforce"``
    # (2026-10-03) that premise is false: R1 bounces every unlabelled ``NEXT: human`` whatever the
    # author's role, and the 10-03..10-08 audit (operator msg-6652) found 5 of 6 R1 bounces were
    # naysayer posts that were genuinely Tier-C and re-posted unchanged plus a label line. So the
    # naysayer now gets the same label guidance; do not read Obj-3 as a reason to remove it.
    Role.IMPLEMENTER: (
        "As the implementer: when you open or update a develop→main pull request, hand to the "
        f"PR-gate — end your reply with `NEXT: {PR_REVIEW_TOKEN} <owner/repo#n>` (the PR ref) so "
        "the independent naysayer review runs before any human merge. The same holds for a turn "
        "that pushes a fix to an open PR (answering REQUEST_CHANGES, or any new commit): end it "
        f"with `NEXT: {PR_REVIEW_TOKEN} <owner/repo#n>`, not `BLOCKED-ON: pr`. Use "
        "`BLOCKED-ON: pr` only once the gate has APPROVEd the current head, or to wait on another "
        "thread's PR. For other work, hand back "
        "to the proposer for a spec-review (`NEXT: <proposer persona>`). You never merge to the "
        "main branch yourself, and you never ask the human to merge: the open PR already requests "
        "the merge and the merge-wait PR list carries it, so a merge is not a Tier-C decision. "
        f"For a genuine Tier-C decision, hand to `{HUMAN_TOKEN}` and name the Tier-C type on the "
        "line above your handoff, e.g.:\n\n"
        f"    TIER-C: {require_admitted('cost', where='handoff example')}\n"
        f"    NEXT: {HUMAN_TOKEN}\n\n"
        + _TIER_C_LABEL_GUIDANCE
        + "\n\n"
        + AUTHOR_OBJECTION_LINE_RULE_PR
        + "\n\n"
        + _IMPLEMENTER_CONTINUE_GUIDANCE
        + "\n\n"
        + READ_TOOLS_GUIDANCE
    ),
    # T-naysayer-omits-tierc-label (Bohr msg-6658 spec, Einstein msg-6657 / go): D1 — `human` only
    # for a Tier-C type, labelled, with the shared label guidance; D2'-b — the TIER-C-CHECK is the
    # Tier-C types and nothing else (manual work goes to the HUMAN-TASK form, an unsettled conflict
    # is no longer a human condition); D2'-a / D2'-c — a non-Tier-C objection still unsettled after
    # the hand-back bound is recorded as `Unresolved objection:` and the design goes to the
    # implementer, so an advisory role cannot stall the thread by handing back forever (Einstein
    # msg-6655).
    # The bound was two hand-backs PER OBJECTION, which never fired when each round raised new
    # objections to the text the last fix added (T-pr-review-threads-outlive-their-prs rounds
    # 77-93). Takahito 2026-12-22: one hand-back per go, all objections together, and none for an
    # advisory objection alone.
    # D6-a (Bohr msg-6684 after PR-gate msg-6663's weakest point, endorsed by Einstein msg-6685):
    # that bound applies only to a NON-Tier-C objection. D6-b' (Bohr msg-6694, replacing D6-b after
    # PR-gate's blocking finding on #469; endorsed by Einstein): a Tier-C objection may be handed
    # back to the proposer AT MOST ONCE (to drop the element or hand it to the human itself), then
    # goes to the human, labelled; straight to the human when no redesign can remove it; never to
    # the implementer at any count.
    Role.NAYSAYER: (
        "As the naysayer: after your critique, hand back to the proposer if a blocking objection "
        "needs a disposition (`NEXT: <proposer persona>`). An advisory objection alone is never a "
        "reason to hand back: carry it along as a suggestion the receiver may take or leave. If "
        "the design is ready to build, with or without such suggestions, hand "
        "to the implementer (`NEXT: <implementer persona>`) — while this project's loop is running "
        "autonomously the conductor builds it directly, otherwise it routes your go to the human "
        "for the Tier-C decision. You are advisory, not a veto. That hand-back for a disposition "
        "also covers an objection whose substance is itself a Tier-C type "
        f"({_TIER_C_SLASH_LIST}), but at most once: name the type in your reply, so the proposer "
        "can either drop that element from the design and re-post it, or accept that it needs a "
        "human decision and hand it to the human with the label itself. If the re-posted design "
        "still carries that element and the proposer has not handed it to the human, hand to the "
        f"human (`NEXT: {HUMAN_TOKEN}`) with that type as the `TIER-C:` label (form below). If no "
        "revision of the design can remove the Tier-C element — an external side effect that has "
        "already happened, or a thread whose purpose is itself Tier-C — hand it to the human with "
        "the label straight away. A Tier-C objection never goes to the implementer, however many "
        "times it has been handed back. Only when the objection is not one of "
        f"{_TIER_C_SLASH_LIST}: you have one hand-back to the proposer for all such objections "
        "together, old and new, since your latest go to the implementer in this thread. The "
        "`HAND-BACKS SINCE LAST GO` count on the REVIEW ROUND line is the number already used (no "
        "line means 0). When it is 1 or more, do not hand back again — record each one still "
        "blocking in your reply "
        "under an `Unresolved objection:` heading with its class and evidence, then hand to the "
        "implementer as below. The PR gate (where the code is reviewed) and the merge policy "
        "decide whether it merges. When you hand to the implementer, put "
        f"exactly `{TIER_C_CHECK_KEYWORD}: {TIER_C_CHECK_NONE}` on the line directly above your "
        "`NEXT:` line, and only after checking that what you approve to build needs no Tier-C "
        f"decision: {_NAYSAYER_CHECK_PROSE}. If any of those applies, hand to the human instead, "
        "with that type as the label."
        + _NAYSAYER_SECURITY_AND_DISPUTE_RULES
        + " Without the check line the conductor does not build "
        "autonomously — it routes your go to the human. Work that only a person can do by hand is "
        f"not Tier-C: use the `{HUMAN_TASK_KEYWORD}:` form above for it. Hand to `{HUMAN_TOKEN}` "
        f"only when the matter is one of the {_TIER_C_COUNT_WORD} Tier-C types, and name the type "
        "on the line directly above your handoff, e.g.:\n\n"
        f"    TIER-C: {require_admitted('irreversible', where='handoff example')}\n"
        f"    NEXT: {HUMAN_TOKEN}\n\n" + _TIER_C_LABEL_GUIDANCE
    ),
}


def build_handoff_protocol_block(role: Role) -> str:
    """The NEXT-emission instruction block to append to ``role``'s adapter system prompt (PR-2b-1).

    Teaching the proposer / implementer / naysayer adapters to end every reply with a ``NEXT:`` line
    is what lets the conductor chain the design loop autonomously (msg-540 / Tier-C decide msg-543).
    The block is the emission counterpart of :func:`resolve_handoff`; both read the reserved
    sentinels from this module so emit and parse never diverge.

    This is a *prompt* (a polite request to a well-behaved model), **not** the safety boundary: the
    conductor's routing guards are the structural enforcement — design→implement handoffs from a
    non-human / non-naysayer author are redirected to the human (Tier-C gate, ADR-2026-06-03-17),
    and a human-terminal turn forces an independent naysayer consult first (Obj2). The role guidance
    here only nudges a cooperating model toward the same outcome.
    """
    return f"{_HANDOFF_PROTOCOL_CORE}\n\n{_ROLE_HANDOFF_GUIDANCE[role]}\n"


# T-naysayer-conditional-proceed-on-small-fixmin (design Bohr msg-7950 → msg-7960, Einstein's go
# msg-7961; PR 2 of 2). The naysayer's third exit, "conditional proceed": a go to the implementer
# that carries the remaining small blocking objections as conditions. It is deliberately NOT part
# of the static Role.NAYSAYER block above: it is offered per turn, by the conductor, and only
# when the project's ``[naysayer_gating].conditional_proceed`` is ``issuing``
# (:func:`conditional_proceed_notice`). Absent / ``verify_only`` / an unknown value → no notice,
# so the naysayer's prompt is byte-identical to before and the exit simply does not exist
# (msg-7960 Obj-5-1). The formats below are the ones the PR gate reads
# (``spirrow_mindwire.design_conditions``): change one, change both.
NAYSAYER_CONDITIONAL_PROCEED_GUIDANCE = (
    "CONDITIONAL PROCEED (offered in this project): a third exit, besides handing back to the "
    "proposer and handing a sound design to the implementer. When every blocking objection you "
    "raise in this reply is small and its fix is already fully determined, you may hand to the "
    "implementer with those objections as conditions to apply, instead of handing back to the "
    "proposer for another round. You may use it only when ALL FIVE of these hold; if any one "
    "does not, hand back to the proposer as usual:\n"
    "(1) every blocking objection in this reply has `fix_weight: small` and a non-empty "
    "`fix_min`;\n"
    "(2) each `fix_min` admits exactly one way to apply it: the implementer does not have to "
    "choose between alternatives;\n"
    "(3) no `fix_min` changes acceptance criteria, scope, a test boundary or a public interface "
    "(narrowing what will be accepted, or moving where it is tested, is a design change, not a "
    "condition);\n"
    "(4) no `fix_min` conflicts with what a human decided in this thread, or re-imposes an "
    "option the proposer explicitly rejected with `採用=cut` or `採用=own`; such a conflict goes "
    "through the normal hand-back path, and its hand-back bound;\n"
    "(5) none of them is a Tier-C type: the `TIER-C-CHECK` line below is required as for any "
    "go.\n"
    "At most one conditional go per thread, ever: do not issue one in a thread that already "
    "carries a go to the implementer (conditional or not), and never issue a second one, "
    "including after an abort. Hand back as usual instead.\n"
    "Form of a conditional go: your reply carries its objections block as usual (it is the one "
    "canonical source of each condition's text), and, on lines of their own, `Conditions (k):` "
    "followed by exactly k lines `Cond-<round>-<n>`, one per blocking objection of this reply "
    "and none for an advisory one, where <round> is your review round and <n> is the "
    "objection's 1-based position in the objections array. List the ids only; do not restate "
    "the `fix_min`. End as any go does: "
    f"`{TIER_C_CHECK_KEYWORD}: {TIER_C_CHECK_NONE}` directly above `NEXT: <implementer persona>`."
    " For example, with two blocking objections in round 3:\n\n"
    "    Conditions (2):\n"
    "    Cond-3-1\n"
    "    Cond-3-2\n\n"
    "If the implementer hands a condition back to you as `Cond-<r>-<n>: not applied — <reason>` "
    "(`not applied — split` included), you have exactly two choices: (c) hand back to the "
    "proposer as an ordinary hand-back, which counts towards the hand-back bound, or (d) if "
    "it is a Tier-C type, hand to the human with the label. In that same reply put, on a line of "
    "its own, `Conditions-aborted: <msg-id of the conditional go>`, naming that go's msg-id "
    "exactly. The aborted go's objections return to the ordinary hand-back path; you may not "
    "drop a condition, replace it with another, or turn it into an unconditional go. Write the "
    "`Conditions (k):` and `Conditions-aborted:` lines only for these purposes: the PR gate reads "
    "them from the thread and holds any pull request of a thread where they are ambiguous."
)


def conditional_proceed_notice(issuing: bool) -> str | None:
    """The per-turn naysayer notice offering the conditional exit, or ``None`` (not offered).

    ``issuing`` is ``ConditionalProceedMode.issues`` for the thread's project: true only for the
    value ``issuing``. Every other state — key absent, ``verify_only``, an unknown value, an
    unreadable setting — offers nothing (msg-7960 Obj-5-1: fail towards not issuing).
    """
    return NAYSAYER_CONDITIONAL_PROCEED_GUIDANCE if issuing else None


def build_roster_notice(roster: Mapping[str, Role]) -> str | None:
    """The per-turn notice naming every participant a ``NEXT:`` line may address, or ``None``.

    T-naysayer-invents-next-participant D-1 (Bohr msg-8588 → msg-8591 → msg-8594, then
    Einstein's go with no objections). No prompt carried the roster's names, so a turn told to write
    ``NEXT: <implementer persona>`` had to guess the persona from the thread's authors, and invented
    one (``Curie``, ``Gauss``, ...) that the conductor could not resolve. This puts the names on
    every turn's prompt, for every role, from the same roster :func:`resolve_handoff` reads.

    The text lives here, beside :func:`build_handoff_protocol_block`, so the vocabulary the prompt
    teaches and the vocabulary the parser accepts come from one file (msg-8594 Obj-2-2). The
    reserved words are named one by one (``HUMAN_TOKEN``; the retired ``OPERATOR_TOKEN`` is no
    longer taught, T-retire-operator-identity-and-scope-next-fermi), never derived from
    the set the parser accepts: that set still holds the retired ``NONE_TOKEN``, and a future
    deprecated word added to it must not reach the prompt by default (msg-8594 Obj-2-1).

    Entries are listed in roster order; a role the roster does not hold simply does not appear.
    An empty roster gives ``None``, so the prompt is byte-for-byte as before (msg-8591 (e)).
    """
    if not roster:
        return None
    participants = ", ".join(f"{identity} = {role.value}" for identity, role in roster.items())
    return (
        f"Participants of this thread: {participants}.\n"
        f"A NEXT: line names exactly one of these names, or the reserved word "
        f"{HUMAN_TOKEN}. No other name resolves."
    )


def _resolve_participant(roster: Mapping[str, Role], token: str) -> Handoff:
    """Resolve a non-sentinel token: identity name first, then a role name (D1).

    The identity match always wins, so a roster where an identity happens to be spelled like a
    role keeps its current behaviour. Only when no identity matches is the token compared with the
    :class:`Role` values; it resolves when exactly one identity holds that role in THIS roster at
    THIS moment, so no fixed role→persona map exists anywhere (identity and role stay separate
    axes; the roster decides). Zero or several holders is ``ABSENT`` with
    ``role_alias_unresolved`` set (``IDENTITY_ROLE_AMBIGUOUS``), so it is not mistaken for a typo.
    Everything downstream (guard (i), the self-handoff check, the spawnability check) reads
    ``Handoff.identity`` and so sees the resolved identity (D2).
    """
    match = _roster_lookup(roster, token)
    if match is not None:
        identity, role = match
        return Handoff(HandoffKind.ROLE, identity=identity, role=role, token=token)
    alias = _role_alias(token)
    if alias is None:
        return Handoff(HandoffKind.ABSENT, token=token)
    holders = [identity for identity, role in roster.items() if role is alias]
    if len(holders) != 1:
        return Handoff(HandoffKind.ABSENT, token=token, role_alias_unresolved=True)
    return Handoff(
        HandoffKind.ROLE, identity=holders[0], role=alias, token=token, via_role_alias=True
    )


def _role_alias(token: str) -> Role | None:
    """The :class:`Role` whose value is ``token`` (casefolded), or ``None``."""
    folded = token.casefold()
    for role in Role:
        if role.value == folded:
            return role
    return None


def _wake_lookup(roster: Mapping[str, Role], wake: str) -> tuple[str, Role] | None:
    """Resolve a STOP line's ``wake`` the way magickit's ``_lookup_wake`` does (S3b-3).

    magickit looks the wake up as given and then by its ADR-11 key
    (:func:`~spirrow_mindwire.identity.normalize.normalize_identity_key`), so a spelling it
    accepts — ``PR_Gate_Relay`` for ``pr-gate-relay`` — must resolve here too, or the line is
    read as MALFORMED and no disposition is sent for a wake magickit would have taken. The
    conformance vectors are in ``tests/test_stop_wake_adr11_conformance.py``. The value sent is
    always the roster's canonical spelling.
    """
    resolved = _roster_lookup(roster, wake)
    if resolved is not None:
        return resolved
    key = normalize_identity_key(wake)
    if key and key != wake and key in roster:
        return key, roster[key]
    return None


def _roster_lookup(roster: Mapping[str, Role], name: str) -> tuple[str, Role] | None:
    """Case-insensitive identity→role lookup; returns the **canonical** (identity, role)."""
    direct = roster.get(name)
    if direct is not None:
        return name, direct
    folded = name.casefold()
    for identity, role in roster.items():
        if identity.casefold() == folded:
            return identity, role
    return None


__all__ = [
    "ACCEPT_NEW_FORMS",
    "BLOCKED_ON_EXAMPLE",
    "BLOCKED_ON_KEYWORD",
    "FERMI_IDENTITY",
    "HUMAN_TASK_FORM_EXAMPLE",
    "HUMAN_TASK_KEYWORD",
    "HUMAN_TOKEN",
    "NAYSAYER_CONDITIONAL_PROCEED_GUIDANCE",
    "NONE_MALFORMED_AFTER",
    "NONE_TOKEN",
    "OPERATOR_FORM_EXAMPLE",
    "OPERATOR_MALFORMED_AFTER",
    "OPERATOR_TASK_KEYWORD",
    "OPERATOR_TOKEN",
    "PR_REVIEW_TOKEN",
    "STOP_DONE",
    "STOP_DONE_EXAMPLE",
    "STOP_FORM_EXAMPLES",
    "STOP_TRIGGER_ARMS",
    "STOP_WAKE_ROLES",
    "TIER_C_CHECK_KEYWORD",
    "TIER_C_CHECK_NONE",
    "TIER_C_LABELS",
    "Handoff",
    "HandoffKind",
    "HumanAsk",
    "MalformedHandoff",
    "MismatchReason",
    "OperatorFault",
    "StopLine",
    "StopStatus",
    "TerminalView",
    "build_handoff_protocol_block",
    "build_roster_notice",
    "conditional_proceed_notice",
    "declares_no_tier_c",
    "declares_tier_c",
    "human_task_refused",
    "malformed_notice",
    "next_participant_of",
    "none_refused_after_cutoff",
    "normalise_tier_c_label",
    "operator_refused_after_cutoff",
    "parse_next_token",
    "posted_at_of",
    "pr_review_target",
    "refused_by_terminal_form",
    "resolve_handoff",
    "resolve_head_handoff",
    "scope_fermi_handoff",
    "settles_by_terminal_form",
    "terminal_form_roster_free",
    "terminal_form_view",
]
