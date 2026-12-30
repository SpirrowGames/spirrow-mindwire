"""The two head-keyed facts :func:`~spirrow_mindwire.gate_admission.gate_admission` reads back.

``gate_admission`` is stateless by design (v0.3.1 §A-2: GitHub is the state store, never a
mindwire-side counter or a ``next_at`` file). Two of its inputs are nevertheless *history* —
"has the gate already produced a verdict on this head?" (``verdict_heads``, R6) and "has the
implementer already been sent back on this head?" (``implementer_routed_heads``, R5 / R1d) — so
they have to be recovered from somewhere durable. The design's answer is: from the design
thread itself, off the conductor's own ``pr-gate-relay`` messages. This module is that reader,
and the writer for the one record that does not already exist.

Why a module and not two helpers on the conductor
-------------------------------------------------

The write side and the read side of a marker are the same fact stated twice, and the failure
mode when they drift is silent: R5 stops firing, an implementer is re-dispatched at a red head
it already failed to fix, and nothing anywhere reports an error. Keeping
:func:`render_ci_route_marker` and :func:`ci_route_heads` in one file lets one test drive the
round trip (write → parse → the same head), which is the only test that can catch drift.

What is a NEW record here and what is not (design §5.2A.5)
----------------------------------------------------------

Only ONE new record is sanctioned: the ci-route marker, written **on R4 only**. Deferrals — the
frequent case — write nothing at all, which is precisely why R5's input cannot be derived by
counting messages and needs this marker. The byte form below is the design's, verbatim.

T-ci-wait-misreads-conflicting-pr-as-no-ci (D2 v0.5') amends this in two places. R1c (a
conflicting head sent back to the implementer) writes the SAME ci-route marker with a ``cause``
field, so R5 / R1d read one head set (Obj-1-2). And one deferral does write: the first R1e on a
(head, base) whose ``mergeable`` stays UNKNOWN through the in-tick re-reads posts the
mergeable-unknown marker, because the R1e / R1f cap needs a start time GitHub does not provide
(:func:`mergeable_unknown_since`). Every other deferral still writes nothing.

``verdict_heads`` adds no record. The verdict relay is a message the conductor already posts on
every gate firing; this only *names the head in its heading*, which is the form
:func:`gate_admission`'s own parameter documentation calls for ("a marker or heading naming the
head is enough"). Before this, the relay named the PR but not the SHA, so the thread recorded
that a verdict existed without recording what it was a verdict *on* — enough to read, not
enough to key R6 by.

Both readers are deliberately restricted to messages authored by the conductor's relay author.
A critique that quotes a marker (this arc's own review turns have quoted markers verbatim) must
not be read as one, and the same restriction is what
:meth:`~spirrow_mindwire.conductor.core.Conductor._attested` applies to attestation stamps for
the same reason. Author filtering is not authentication — the chatroom accepts any author string
(see ``_is_human``'s statement of the same trust model) — it is noise rejection, and the two
facts it feeds only ever make the conductor do *less*: R6 suppresses a re-fire and R5 stops a
re-dispatch. A forged marker cannot make the loop act, only make it stop and ask a human.

The one exception: the ci-hold marker (T-pr-event-advances-thread R2 / R11)
---------------------------------------------------------------------------

1b (:mod:`spirrow_mindwire.pr_event_advance`) re-fires the gate ONCE when a CI-pending
``COMMENT`` relay is the thread's tail and CI has since reached a terminal state on the same
head. Two consequences live here:

* :func:`render_ci_hold_marker` / :func:`ci_hold_head` are the writer and reader of the marker
  that says "this relay is a CI-pending hold on head H". The writer is called by
  ``orchestrator._post_design_relay`` ONLY when the L1 CI-gate short-circuited on ``PENDING``
  (never ``UNKNOWN``, never ``FAILURE``: re-firing either would reproduce the same answer). It
  adds no new record — it annotates a relay the conductor already posts (design §5.2A.5 shape).
* :func:`verdict_heads` does NOT count a relay that carries the marker. A CI-pending hold is a
  short-circuit in L1; no opinion on the diff was ever produced, so R6 (``ALREADY_REVIEWED``,
  "do not buy a second opinion on the same diff") must not treat it as a verdict. Counting it
  would make every 1b re-fire stop at R6 without waking the model.

T-fix-push-never-regates D2' widens "hold" from the marker to :func:`ci_wait`, which also reads
a marker-less L1 hold (every ``ci=unknown`` one, and ``ci=pending`` ones older than the marker)
off the relay's own heading, ``VERDICT:`` line and L1 opening. 1b and :func:`verdict_heads` both
read it, so they cannot disagree about what a wait is.

This is the one place the trust model above loosens: a forged ci-hold marker under the relay
author can make the loop do *more*, not less — at most ONE extra gate firing on that head,
because the real verdict the re-fire produces carries no marker and is counted by R6 from then
on. The author restriction is unchanged, so the forger would already have to post as
``pr-gate-relay``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Literal

from ..gate_admission import GateAdmission
from ..github.client import CiState, ReviewEvent
from ..github.reviews import parse_verdict_footer
from ..naysayer.pr_review import (
    CI_GATE_PENDING_OPENING,
    CI_GATE_UNKNOWN_OPENING,
    ObjectionParse,
    parse_objections,
)

#: The reserved author under which the conductor's PR-gate verdict relay (and the R3/R4/R5
#: admission posts) are written. Both readers below are restricted to messages authored under
#: this name (noise rejection, not authentication — see module docstring). The constant lives
#: here rather than in a writer module because two writers now exist (``conductor.core`` for the
#: admission posts, ``orchestrator._post_design_relay`` for the verdict) and both readers live
#: here; duplicating the literal is the exact drift that flips ``verdict_heads`` silently empty
#: (T-pr-gate-relay-belongs-to-the-conductor msg-2835 §4 C-2). ``gate_records`` owns the record
#: vocabulary — the leaf module both writers depend on — so one file defines the string.
RELAY_AUTHOR = "pr-gate-relay"

#: The review-request receiving thread (T-gate-fires-on-review-request v1.1 §A): one per PR,
#: ``T-gate-request-<repo>-<n>``, opened by the review-request trigger for a member's PR. It has
#: no AI implementer, whatever the roster says: no verdict on a member's PR may start a turn that
#: pushes to it, and none may hand it to the human either (one human turn per member PR). So the
#: conductor dispatches no implementer there, and every gate post that would end in
#: ``NEXT: human`` ends in ``STOP: done`` instead (:func:`receiving_terminal`). Defined here, the
#: leaf both relay writers (``conductor.core`` and ``orchestrator``) already import.
RECEIVING_THREAD_PREFIX = "T-gate-request-"
_RECEIVING_RE = re.compile(rf"^{re.escape(RECEIVING_THREAD_PREFIX)}.+-\d+$")
#: What a receiving thread's gate posts end in instead of a ``NEXT:`` hand-off.
RECEIVING_TERMINAL = "STOP: done"


def is_receiving_thread(thread_id: str) -> bool:
    """Whether ``thread_id`` is a review-request receiving thread (see above)."""
    return _RECEIVING_RE.match(thread_id) is not None


#: The ci-route marker, byte-for-byte from design v0.3.1 §5.2A.5:
#: ``<!-- mindwire:ci-route v1 {"head":"<sha>","conclusion":"failure","checks":["gate"]} -->``
_CI_ROUTE_OPEN = "<!-- mindwire:ci-route v1 "
_CI_ROUTE_CLOSE = " -->"

#: Tolerant on read, exact on write. The JSON payload is matched non-greedily up to the closing
#: comment so a marker that a later version pretty-prints, or that a chatroom renderer has
#: re-wrapped, still parses; anything that is not a JSON object between the two delimiters is
#: skipped rather than raising.
_CI_ROUTE_RE = re.compile(r"<!--\s*mindwire:ci-route\s+v1\s+(\{.*?\})\s*-->", re.DOTALL)

#: The head SHA on a verdict relay's heading line. Anchored to the END of the FIRST line, which
#: is the only place :func:`render_relay_heading` writes it. Scanning the whole body would read a
#: SHA out of a quoted critique — the same mistake ``_attested`` documents for stamps.
_RELAY_HEAD_RE = re.compile(r"@\s*([0-9a-fA-F]{7,40})\s*$")


def normalize_sha(sha: str) -> str:
    """Lower-case a hex SHA so a head from GitHub and one read back from a body compare equal.

    :func:`gate_admission` tests membership with ``in`` against a ``frozenset[str]``, i.e. exact
    string equality. GitHub's API answers lower-case, but a marker or heading travels through
    human hands (a quoted body, a hand-written correction), so both sides are normalised at
    every boundary rather than trusting one producer's casing.
    """
    return sha.strip().lower()


#: Why the implementer was sent back on a head (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.2,
#: Obj-1-2). ``ci-red`` is R4; ``conflict`` is R1c. One marker, one head set
#: (``implementer_routed_heads``) for both — the field exists so a person reading the thread, and
#: the resume check (:mod:`.gate_resume`), can tell the two apart. A marker written before the
#: field existed has no ``cause`` and was written by R4, so it reads as :data:`CI_ROUTE_CI_RED`.
CI_ROUTE_CI_RED: Final = "ci-red"
CI_ROUTE_CONFLICT: Final = "conflict"
CiRouteCause = Literal["ci-red", "conflict"]


def render_ci_route_marker(
    *,
    head: str,
    cause: CiRouteCause,
    conclusion: str | None = None,
    checks: Sequence[str] = (),
) -> str:
    """The R4 / R1c marker for ``head``, in the design's compact form.

    ``cause`` has no default: a writer must say which rule sent the implementer back. For
    ``ci-red`` (R4) ``conclusion`` is required and ``checks`` names the red checks; for
    ``conflict`` (R1c) neither is written — a merge state is not a check conclusion, and
    putting ``"conflicting"`` into ``conclusion`` would mix two kinds of value in one field
    (v0.2). Only ``head`` is read back by :func:`ci_route_heads`, so a change to the other fields
    cannot break R5 / R1d — the ``>`` escape below is what makes that true. Without it a check
    name containing ``}`` followed by ``-->`` (GitHub check-run names are arbitrary strings,
    written in the target repo's workflow) would close this comment early, and the reader's
    non-greedy capture would truncate the payload.
    """
    fields: dict[str, object] = {"head": normalize_sha(head), "cause": cause}
    if cause == CI_ROUTE_CI_RED:
        if conclusion is None:
            raise ValueError("a ci-red ci-route marker needs a conclusion")
        fields["conclusion"] = conclusion
        fields["checks"] = list(checks)
    elif cause == CI_ROUTE_CONFLICT:
        if conclusion is not None or checks:
            raise ValueError("a conflict ci-route marker carries no conclusion or checks")
    else:
        raise ValueError(f"unknown ci-route cause: {cause!r}")
    payload = json.dumps(fields, separators=(",", ":"), ensure_ascii=True)
    # ``>`` is never JSON syntax — it can only occur inside a string value — so escaping it here
    # makes ``-->`` structurally impossible inside the payload, and _CI_ROUTE_RE's non-greedy
    # capture can no longer stop short of this marker's own closing brace. json.loads restores
    # the character, so the value a reader gets back is unchanged. Tab/newline/CR were already
    # safe (ensure_ascii turns them into backslash escapes); a plain space was not.
    payload = payload.replace(">", "\\u003e")
    return f"{_CI_ROUTE_OPEN}{payload}{_CI_ROUTE_CLOSE}"


def ci_route_heads(bodies: Iterable[str]) -> frozenset[str]:
    """Every head named by a ci-route marker in ``bodies`` — ``gate_admission``'s R5 input.

    A malformed marker contributes nothing instead of raising: the caller is a scheduled loop
    reading a thread it does not control, and one unparseable comment must not stop the tick.
    The cost of dropping one is bounded and known — R5 does not fire for that head, so a second
    red routes an implementer instead of a human, which is R4's behaviour — strictly more
    conservative than the pre-wiring path, which fired the gate regardless of CI (see
    :class:`~spirrow_mindwire.conductor.core.CheckRollupSource` and the "pre-wiring behaviour"
    log line beside it, both of which name firing the gate as what came before).
    """
    heads: set[str] = set()
    for body in bodies:
        for raw in _CI_ROUTE_RE.findall(body):
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            head = payload.get("head")
            if isinstance(head, str) and head.strip():
                heads.add(normalize_sha(head))
    return frozenset(heads)


def ci_route_entries(bodies: Iterable[str]) -> frozenset[tuple[str, str]]:
    """Every ``(head, cause)`` named by a ci-route marker in ``bodies``.

    The same tolerant read as :func:`ci_route_heads`, plus the cause. A marker with no ``cause``
    predates the field and was written by R4, so it reads as :data:`CI_ROUTE_CI_RED`; a marker
    whose ``cause`` is anything else is skipped (a reader must not guess which rule wrote it).
    Admission never reads this — R5 / R1d key on the head alone; the resume check does, because
    "verify the implementer may be resumed" means a red rollup for one cause and a conflicting
    head for the other.
    """
    entries: set[tuple[str, str]] = set()
    for body in bodies:
        for raw in _CI_ROUTE_RE.findall(body):
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            head = payload.get("head")
            cause = payload.get("cause", CI_ROUTE_CI_RED)
            if not (isinstance(head, str) and head.strip()):
                continue
            if cause not in (CI_ROUTE_CI_RED, CI_ROUTE_CONFLICT):
                continue
            entries.add((normalize_sha(head), cause))
    return frozenset(entries)


#: The mergeable-unknown marker (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.5 / v0.5'):
#: ``<!-- mindwire:mergeable-unknown v1 {"head":"<sha>","base":"<sha>","since":"<ISO 8601>"} -->``
#: Written once per (head, base), by the conductor, on the first R1e that GitHub's in-tick
#: re-reads did not settle. ``since`` is the R1e / R1f clock: GitHub offers no timestamp for
#: "mergeable became UNKNOWN" (``updatedAt`` moves on every PR event, Obj-3-1; ``committedDate``
#: predates it by the whole review, Obj-4-1), so the conductor records its own. The time is in
#: the payload, not taken from the post's server timestamp, because readers here take bodies
#: only (Obj-5-1); trusting a time written in a body is why the reader is narrowed to relay
#: posts by its caller and drops a time in the future.
_MERGEABLE_UNKNOWN_OPEN = "<!-- mindwire:mergeable-unknown v1 "
_MERGEABLE_UNKNOWN_CLOSE = " -->"
_MERGEABLE_UNKNOWN_RE = re.compile(
    r"<!--\s*mindwire:mergeable-unknown\s+v1\s+(\{.*?\})\s*-->", re.DOTALL
)


def render_mergeable_unknown_marker(*, head: str, base: str, since: datetime) -> str:
    """The marker recording that ``mergeable`` was first seen UNKNOWN on (head, base) at ``since``.

    ``since`` must be timezone-aware; it is written in UTC. The payload is two hex SHAs and an
    ISO timestamp, so nothing in it can close the comment early.
    """
    if since.tzinfo is None:
        raise ValueError("since must be timezone-aware")
    payload = json.dumps(
        {
            "head": normalize_sha(head),
            "base": normalize_sha(base),
            "since": since.astimezone(UTC).isoformat(),
        },
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return f"{_MERGEABLE_UNKNOWN_OPEN}{payload}{_MERGEABLE_UNKNOWN_CLOSE}"


def mergeable_unknown_since(
    bodies: Iterable[str], head: str, base: str, now: datetime
) -> datetime | None:
    """The oldest well-formed ``since`` recorded for (``head``, ``base``), or ``None``.

    Callers pass :data:`RELAY_AUTHOR` bodies only, as for every reader here: a person's post, or
    a marker quoted inside another author's post, must not set the clock. Tolerant on read: a
    payload that is not JSON, names another (head, base), lacks a parseable timezone-aware
    ``since``, or has a ``since`` later than ``now`` contributes nothing. The last rule is the
    one that matters — a future ``since`` would keep ``now - since`` under the cap forever and
    bring back the endless DEFER Obj-3-1 closed. A dropped marker means ``None``: the caller
    writes a fresh one and the cap counts from there. The OLDEST valid time wins, so a later
    marker for the same pair cannot push the cap out.
    """
    want = (normalize_sha(head), normalize_sha(base))
    oldest: datetime | None = None
    for body in bodies:
        for raw in _MERGEABLE_UNKNOWN_RE.findall(body):
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            h, b, t = payload.get("head"), payload.get("base"), payload.get("since")
            if not (isinstance(h, str) and isinstance(b, str) and isinstance(t, str)):
                continue
            if (normalize_sha(h), normalize_sha(b)) != want:
                continue
            try:
                at = datetime.fromisoformat(t)
            except ValueError:
                continue
            if at.tzinfo is None or at > now:
                continue
            if oldest is None or at < oldest:
                oldest = at
    return oldest


#: The ci-hold marker (T-pr-event-advances-thread design §4 / R2). Same envelope shape as the
#: ci-route marker so both are recognisable as mindwire records at a glance.
_CI_HOLD_OPEN = "<!-- mindwire:ci-hold v1 "
_CI_HOLD_CLOSE = " -->"
_CI_HOLD_RE = re.compile(r"<!--\s*mindwire:ci-hold\s+v1\s+(\{.*?\})\s*-->", re.DOTALL)


def render_ci_hold_marker(*, head: str) -> str:
    """The marker a CI-pending ``COMMENT`` relay carries, naming the head CI was pending on.

    Only ``head`` is written; the payload holds no free text, so there is nothing that could
    close the comment early (contrast :func:`render_ci_route_marker`'s ``>`` escape).
    """
    payload = json.dumps({"head": normalize_sha(head)}, separators=(",", ":"), ensure_ascii=True)
    return f"{_CI_HOLD_OPEN}{payload}{_CI_HOLD_CLOSE}"


def ci_hold_head(body: str) -> str | None:
    """The head named by the LAST well-formed ci-hold marker in ``body``, or ``None``.

    Tolerant on read (the same rule as :func:`ci_route_heads`): a malformed marker contributes
    nothing rather than raising. Callers must restrict ``body`` to :data:`RELAY_AUTHOR` messages
    — a critique quoting this marker must not read as a hold.
    """
    found: str | None = None
    for raw in _CI_HOLD_RE.findall(body):
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        head = payload.get("head")
        if isinstance(head, str) and head.strip():
            found = normalize_sha(head)
    return found


def render_admission_heading(pr_ref: str) -> str:
    """The first line of both conductor admission posts (R3/R5 escalation and R4 ci-route).

    One writer for the string, so the 1b reader (:mod:`spirrow_mindwire.pr_event_advance`) and
    the two writers in ``conductor.core`` cannot drift apart silently — the #244 lesson that
    :func:`render_relay_heading` documents (T-pr-event-advances-thread v0.6 R14). The
    parenthetical is a fixed label, not a reason: the rule is on the ``ADMISSION:`` line below.
    Nothing in this module reads this heading; R5 / R6 key only on markers and verdict headings.
    """
    return f"{_ADMISSION_HEADING_PREFIX}{pr_ref}"


#: The fixed prefixes of the two headings above. One constant per heading, read by both the
#: writer and the reader below, so a reworded heading cannot leave the reader matching nothing.
_ADMISSION_HEADING_PREFIX = "PR-gate admission (pre-gate CI wait) — "
_RELAY_HEADING_PREFIX = "PR-gate (Tier B independent naysayer) — "


def _first_line(body: str) -> str:
    stripped = body.strip()
    return stripped.splitlines()[0].strip() if stripped else ""


def admission_heading_pr_ref(body: str) -> str | None:
    """The PR ref named on an admission post's heading (:func:`render_admission_heading`).

    ``None`` when the first line is not that heading. Reads the first line only, for the same
    reason :func:`verdict_heads` does: a critique quoting a heading must not read as one. The
    returned ref is raw; the caller normalises it with ``parse_pr_ref``.
    """
    line = _first_line(body)
    if not line.startswith(_ADMISSION_HEADING_PREFIX):
        return None
    ref = line[len(_ADMISSION_HEADING_PREFIX) :].strip()
    return ref or None


def render_admission_line(admission: GateAdmission, rule: str) -> str:
    """The ``ADMISSION:`` line every admission post carries directly under its heading.

    One writer for the string, read back by :func:`admission_line` (the decision material's
    human-stop kind, :mod:`.human_stop`). The five admission posts in ``conductor.core`` all write
    ``{heading}\n\n{this line}\n\n...``.
    """
    return f"{_ADMISSION_LINE_PREFIX}{admission.value} (rule={rule})"


_ADMISSION_LINE_PREFIX = "ADMISSION: "
_ADMISSION_LINE_RE = re.compile(
    "^" + re.escape(_ADMISSION_LINE_PREFIX) + r"([a-z_]+) \(rule=([^()\s]+)\)$"
)


def admission_line(body: str) -> tuple[str, str] | None:
    """``(admission, rule)`` from an admission post's ``ADMISSION:`` line, else ``None``.

    Read only where :func:`render_admission_line` puts it: the body's first line must be the
    admission heading (:func:`admission_heading_pr_ref`) and the line must be the first non-blank
    line after it. A post quoting an ``ADMISSION:`` line further down reads as nothing, for the
    same reason :func:`verdict_heads` reads first lines only. ``admission`` is the raw value
    (compare it with ``GateAdmission.<X>.value``); an unknown value is returned as written.
    """
    if admission_heading_pr_ref(body) is None:
        return None
    following = [line.strip() for line in body.strip().splitlines()[1:] if line.strip()]
    if not following:
        return None
    match = _ADMISSION_LINE_RE.match(following[0])
    if match is None:
        return None
    return match.group(1), match.group(2)


def relay_heading_pr_ref(body: str) -> str | None:
    """The PR ref named on a verdict relay's heading (:func:`render_relay_heading`).

    The optional `` @ <sha>`` suffix is dropped. ``None`` when the first line is not the relay
    heading. First line only (see :func:`admission_heading_pr_ref`).
    """
    line = _first_line(body)
    if not line.startswith(_RELAY_HEADING_PREFIX):
        return None
    ref = _RELAY_HEAD_RE.sub("", line[len(_RELAY_HEADING_PREFIX) :]).strip()
    return ref or None


def relay_heading_head(body: str) -> str | None:
    """The normalised ``@ <sha>`` a verdict relay's heading names, or ``None``.

    ``None`` both when the first line is not the relay heading and when it is one written with
    ``head=None`` by :func:`render_relay_heading`. First line only, like
    :func:`relay_heading_pr_ref`. The round trip is pinned by
    ``tests/test_pr_ownership.py::test_relay_heading_head_round_trips_render_relay_heading``.
    """
    line = _first_line(body)
    if not line.startswith(_RELAY_HEADING_PREFIX):
        return None
    found = _RELAY_HEAD_RE.search(line)
    return normalize_sha(found.group(1)) if found is not None else None


def render_relay_heading(pr_ref: str, head: str | None) -> str:
    """The verdict relay's first line, naming the head when one is known.

    ``head`` is ``None`` when the gate could not resolve one (``PrReviewOutcome.head_sha`` is
    optional — a CI read that failed closed still produces a verdict). The heading then reads
    exactly as it did before this wiring, and :func:`verdict_heads` records nothing for it.
    That is the correct outcome, not a gap to paper over: R6 must dedupe a re-review only when
    it can name the head the first verdict was about.
    """
    heading = f"{_RELAY_HEADING_PREFIX}{pr_ref}"
    return f"{heading} @ {normalize_sha(head)}" if head else heading


#: The ``VERDICT:`` line :func:`~spirrow_mindwire.orchestrator` writes as a relay's second
#: paragraph: ``VERDICT: <event> (ci=<state>)``. Column zero, whole line.
_VERDICT_LINE_RE = re.compile(r"^VERDICT: (?P<event>[A-Z_]+) \(ci=(?P<ci>[a-z_]+)\)$")
#: The CI states an L1 short-circuit ``COMMENT`` can carry (``_ci_gate_response``): a FAILURE is
#: a ``REQUEST_CHANGES`` and is a real send-back (R4's business), never a wait.
_CI_WAIT_STATES = frozenset({CiState.PENDING, CiState.UNKNOWN})


def _paragraphs(body: str) -> list[str]:
    """The non-blank lines of ``body``, stripped of the trailing ``\\r`` a CRLF body leaves."""
    return [line.rstrip("\r") for line in body.strip().splitlines() if line.strip()]


def ci_wait(body: str) -> tuple[str, CiState] | None:
    """``(head, ci state)`` when ``body`` is a relay of an L1 CI-gate wait, else ``None``.

    T-fix-push-never-regates D2' (Bohr msg-9573, Einstein go msg-9574). An L1 short-circuit
    ``COMMENT`` is a record that CI was not green, not a review of the diff (INV-CI-1: the model
    is never called). Two shapes say so:

    1. the ci-hold marker (:func:`ci_hold_head`) — PENDING, written since R2;
    2. the relay's own lines, for the holds written without a marker (every UNKNOWN, and every
       PENDING before R2): the heading names a head (``... @ <sha>``), the next line is
       ``VERDICT: COMMENT (ci=pending|unknown)``, and the line after it opens with one of the
       two L1 hold openings
       (:data:`~spirrow_mindwire.naysayer.pr_review.CI_GATE_PENDING_OPENING` /
       ``CI_GATE_UNKNOWN_OPENING``).

    The third condition is the narrowing the design pre-agreed for the case it asked to be
    checked: the chatroom-replay pass runs BEFORE the L1 gate and re-posts an earlier model
    verdict with the CURRENT ``ci=`` value, so ``VERDICT: … (ci=pending|unknown)`` alone does
    not prove the model was skipped. A replayed verdict's body opens with the model's critique,
    not an L1 opening, so it is still counted by :func:`verdict_heads`.

    Only the first three non-blank lines are read: a critique that quotes a hold is not one
    (the :func:`verdict_heads` discipline). Callers pass :data:`RELAY_AUTHOR` bodies only.
    """
    marked = ci_hold_head(body)
    if marked is not None:
        return marked, CiState.PENDING
    lines = _paragraphs(body)
    if len(lines) < 3 or not lines[0].strip().startswith(_RELAY_HEADING_PREFIX):
        return None
    head = _RELAY_HEAD_RE.search(lines[0].strip())
    verdict = _VERDICT_LINE_RE.match(lines[1])
    if head is None or verdict is None or verdict.group("event") != ReviewEvent.COMMENT.value:
        return None
    try:
        state = CiState(verdict.group("ci"))
    except ValueError:
        return None
    if state not in _CI_WAIT_STATES:
        return None
    opening = lines[2]
    if not (
        (state is CiState.PENDING and opening.startswith(CI_GATE_PENDING_OPENING))
        or (state is CiState.UNKNOWN and opening.startswith(CI_GATE_UNKNOWN_OPENING))
    ):
        return None
    return normalize_sha(head.group(1)), state


def ci_wait_head(body: str) -> str | None:
    """The head of :func:`ci_wait`, or ``None`` — the one reader 1b and :func:`verdict_heads`
    share, so "is this a CI wait" cannot mean two different things in the two places."""
    found = ci_wait(body)
    return found[0] if found is not None else None


def verdict_heads(bodies: Iterable[str]) -> frozenset[str]:
    """Every head named by a verdict relay heading in ``bodies`` — ``gate_admission``'s R6 input.

    A CI-wait relay (:func:`ci_wait`) is skipped (T-pr-event-advances-thread R11, widened by
    T-fix-push-never-regates D2'): it is the L1 CI-gate's hold, not a review of the diff, so it
    must not make R6 refuse the re-fire 1b sends once CI ends on that head.

    One bound on that: the SECOND ``ci=unknown`` wait on the same head IS counted. 1b re-fires
    when its own CI read is terminal; if the gate's read still answers UNKNOWN (the gate's token
    lacks ``Actions: Read`` while 1b's has it — the case ``_ci_gate_response`` names), every tick
    would re-fire and get the same answer. Counting the repeat makes the next re-fire stop at R6
    and reach a person, after exactly one extra firing. A PENDING wait is not bounded here; it
    behaves as R11 always did. See the module docstring for the trust-model note.
    """
    heads: set[str] = set()
    unknown_waits: set[str] = set()
    for body in bodies:
        wait = ci_wait(body)
        if wait is not None:
            head, state = wait
            if state is CiState.UNKNOWN:
                if head in unknown_waits:
                    heads.add(head)
                unknown_waits.add(head)
            continue
        first_line = body.strip().splitlines()[0] if body.strip() else ""
        match = _RELAY_HEAD_RE.search(first_line)
        if match:
            heads.add(normalize_sha(match.group(1)))
    return frozenset(heads)


# ---- R6 keyed by (head, base) (T-enforce-develop-branch-flow-all-repos v0.2 Obj-1-1) ------- #
#
# A verdict reviews the diff of a head AGAINST a base. With the same head, a new base can bring
# changes the first review never saw (a main-bound PR moved to develop), so a verdict only counts
# for R6 on the base it was given against. The verdict relay names that base in this marker; a
# relay without it (every relay written before this change) matches no base, so the gate fires
# again once and the new verdict carries the marker. A relay whose base could not be read gets no
# marker either: an unknown base never suppresses a review.
_VERDICT_BASE_OPEN = "<!-- mindwire:verdict-base v1 base="
_VERDICT_BASE_RE = re.compile(r"^<!-- mindwire:verdict-base v1 base=(?P<base>[^\s>]+) -->$")


def render_verdict_base_marker(base: str) -> str:
    """The line a verdict relay carries naming the base its verdict was given against."""
    return f"{_VERDICT_BASE_OPEN}{base} -->"


def verdict_base(body: str) -> str | None:
    """The base named by ``body``'s verdict-base marker, or ``None`` when it has none (or more
    than one disagreeing — a body that names two bases is not trusted to name either)."""
    found = {m.group("base") for ln in body.splitlines() if (m := _VERDICT_BASE_RE.match(ln))}
    return next(iter(found)) if len(found) == 1 else None


def verdict_heads_on_base(bodies: Iterable[str], base: str | None) -> frozenset[str]:
    """:func:`verdict_heads` over only the relays whose verdict was given against ``base``.

    ``base`` ``None`` answers the empty set; the conductor does not call this with an unread
    base (it keeps the head-only :func:`verdict_heads` then — see ``Conductor._admit``).
    Pinned by tests/test_verdict_base_key.py."""
    if base is None:
        return frozenset()
    return verdict_heads(b for b in bodies if verdict_base(b) == base)


# ---- U3' (T-tier-c-admission-gate, Bohr msg-4774 / msg-4776, Einstein go) -------------------- #
#
# Where a verdict relay sends the loop next. Before this, the rule lived twice — once in
# ``orchestrator._post_design_relay`` (the printed ``NEXT:``) and once in ``conductor.core`` (the
# real stop / dispatch) — and both said "REQUEST_CHANGES → implementer, everything else →
# human". So an APPROVE carrying advisory objections parked at the human, who was then asked
# "fix this nit before merge?" (msg-3630 §1 source 2; this thread's own msg-3817 → msg-3835 →
# PR #325 → msg-3904 spent two human decisions on one merge). The rule now lives ONLY in
# :func:`decide_relay_route`; the relay writer calls it once and both the printed ``NEXT:`` and
# the conductor's branch are read off its answer (Einstein msg-4775 #2).
#
# Merge authority is preserved structurally: the human merges main-bound PRs, the loop merges
# develop-bound ones (CLAUDE.md: develop への self-merge は自走可). So an APPROVE goes to the human
# unless it is the FIRST advisory-carrying APPROVE on a PR (one implementer triage turn) or its
# base is on the :data:`AUTO_MERGE_BASES` allow-list with CI SUCCESS (the MERGE route,
# T-gate-relay-routes-develop-approvals-to-human D1). Every misread — an unread base, an unread
# history, a non-SUCCESS CI — fails toward the human or toward exactly one extra implementer turn,
# never toward a merge of a main-bound PR (msg-4774 "パーサー", msg-7574 D1).


class RelayRoute(StrEnum):
    """The one routing answer the verdict relay produces (msg-4776 #2)."""

    IMPLEMENTER = "implementer"
    HUMAN = "human"
    #: Wake the implementer to merge the PR itself (T-gate-relay-routes-develop-approvals-to-human
    #: D1). Only an APPROVE on a base in :data:`AUTO_MERGE_BASES` with CI SUCCESS gets here.
    MERGE = "merge"


#: The PR base branches whose APPROVE the loop merges itself instead of parking at the human
#: (T-gate-relay-routes-develop-approvals-to-human D1, Bohr msg-7574 / msg-7582). An ALLOW-list
#: on purpose, never "anything but main": ``release/*``, an unexpected branch, and ``None`` (the
#: base could not be read) all keep the human route, so a misread still fails toward the human
#: and main-bound PRs are routed exactly as before. A module constant, not a parameter: the
#: reason is in :func:`decide_relay_route`'s docstring.
AUTO_MERGE_BASES: frozenset[str] = frozenset({"develop"})


#: The line an APPROVE → human relay carries above its ``NEXT: human``. Such a hand-off is a merge
#: WAIT, not a Tier-C decision: opening a PR whose merge is the human's already asked for the merge,
#: and the merge-wait PR list carries it (Takahito, T-decider-tierc-v2-all-escalations msg-4361
#: "main へのマージは判断点から外す ... PR 作成時点で既にエスカレーションになっている";
#: restated 2026-10-03). U3' (msg-4772 / msg-4774) labelled it ``TIER-C: merge-protected``, which
#: put every merge wait on the to-do board as a decision. ``NEXT: human`` stays so head_skip parks
#: the thread and 1b (:mod:`~spirrow_mindwire.pr_event_advance`) resumes it on merge / close; the
#: conductor stops with ``StopReason.MERGE_WAIT``, which neither notifies nor pushes a card, and
#: :func:`~spirrow_mindwire.conductor.parked_lane.classify_parked` files it in the merge-wait
#: lane. The line is column-zero and starts with :data:`MERGE_WAIT_MARK`, the one thing
#: :func:`is_merge_wait_relay` reads.
MERGE_WAIT_MARK = "MERGE-WAIT:"
MERGE_WAIT_LINE = (
    f"{MERGE_WAIT_MARK} この PR は merge 待ち一覧に載っています (Tier-C の判断依頼ではありません)。"
    "merge か close を検知したら自動で再開します。"
)


def is_merge_wait_relay(body: str) -> bool:
    """Does ``body`` carry the column-zero :data:`MERGE_WAIT_MARK` line a merge-wait relay writes?

    Same trust model as the rest of this module: a forged line can only file a head in the
    merge-wait lane, and the PR it names is on the merge-wait list anyway."""
    return any(line.startswith(MERGE_WAIT_MARK) for line in body.splitlines())


#: Appended (above the ``NEXT:`` line) ONLY on the first-advisory → implementer route, so the
#: implementer knows on the spot what to do with an advisory-only APPROVE without its global
#: system prompt growing for a PR-gate edge case (Einstein msg-4775 #1, Bohr msg-4776 #1 — text
#: verbatim from msg-4776). It must never contain a column-zero objections sentinel or a verdict
#: footer: :func:`prior_advisory_approvals` re-parses relay bodies, and the instruction must not
#: change what they parse as.
ADVISORY_SELF_TRIAGE_INSTRUCTION = (
    "Advisory のみの APPROVE。human に「直すか」を聞かずに、自分で裁くこと: 安く直せるなら同じ "
    "PR で直して push する (再ゲートになる)。見送る advisory は `DECIDED: <どれを> — <理由>` を "
    "1 行ずつ書く。見送りだけで終える場合は、最後に `NEXT: pr-review <この PR>` を書いて gate に"
    "戻す (head が同じなら前回の APPROVE が再掲され、PR の base に応じて自動 merge か merge 待ちに"
    "進む)。どちらに進むかは gate が決めるので、`TIER-C:` 行や `NEXT: human` で merge を"
    "頼まないこと。"
)

#: The cap-round variant of :data:`ADVISORY_SELF_TRIAGE_INSTRUCTION` (T-advisory-triage-text-at-
#: review-cap v0.2, Bohr msg-15080 / msg-15082, Einstein go). The relay appends it instead of the
#: pre-cap text only when the outcome says the APPROVE was judged on the review-cap round
#: (``PrReviewOutcome.at_review_cap``): a push there becomes the final check and reaches the human
#: as ``changed_after_approve``, so the advisories are recorded as deferred rather than fixed.
#: Same constraints as the pre-cap text: one line, no column-zero objections sentinel, verdict
#: footer, ``MERGE-WAIT:`` / ``MERGE-SELF:`` line, and ``NEXT:`` only inside backticks
#: (tests/test_advisory_triage_at_review_cap.py::test_cap_instruction_is_inert_to_relay_readers).
ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP = (
    "Advisory のみの APPROVE (レビュー上限の回)。この PR にはもう push しないこと: 上限に達して"
    "いるので、push すると再レビューではなく最終確認になり、承認後の変更として human に回る。"
    "advisory は 1 件ずつ `DECIDED: <どれを> — <理由>` で見送りを記録する。見送るだけのものと、"
    "後で直すと約束するものを分けて書き、約束するものには追跡先の thread ID を DECIDED に添える。"
    "最後に `NEXT: pr-review <この PR>` を書いて gate に戻す (head が同じなので前回の APPROVE が"
    "再掲され、PR の base に応じて自動 merge か merge 待ちに進む)。`TIER-C:` 行や `NEXT: human` "
    "で merge を頼まないこと。"
)


#: The column-zero mark a MERGE-route relay carries (D5). 1b
#: (:mod:`~spirrow_mindwire.pr_event_advance`) reads it off the relay tail and stays silent when the
#: PR is merged or closed, because the implementer woken by this relay owns the terminal report —
#: two writers of the same fact is the double-advance Einstein found (msg-7575 #2, msg-7577). The
#: line is rendered by :func:`render_merge_self_line` and also names the PR and the reviewed head,
#: which :data:`MERGE_SELF_INSTRUCTION` refers to.
MERGE_SELF_MARK = "MERGE-SELF:"


def render_merge_self_line(pr_ref: str, head_sha: str) -> str:
    """The ``MERGE-SELF:`` line of a MERGE-route relay: the PR and the head the gate reviewed."""
    return (
        f"{MERGE_SELF_MARK} pr={pr_ref} head={head_sha} — base は自動 merge の許可リスト内。"
        "merge はこのスレッドの implementer が行う (Tier-C の判断依頼ではない)。"
    )


#: The two fields :func:`render_merge_self_line` writes, read back. Column zero, ``pr=`` then
#: ``head=``; the rest of the line (the prose after them) is not read.
_MERGE_SELF_FIELDS_RE = re.compile(
    rf"^{re.escape(MERGE_SELF_MARK)} pr=(?P<pr>\S+) head=(?P<head>[0-9A-Fa-f]+)(?:\s|$)"
)


def merge_self_fields(body: str) -> list[tuple[str, str]]:
    """Every column-zero ``MERGE-SELF: pr=<ref> head=<sha>`` line in ``body``, as ``(ref, sha)``.

    The gate resume (:func:`~.gate_resume.resume_candidate`, T-guard-i-blocks-post-merge-
    readonly-checks) reads these to find the PR and head a MERGE relay was about. A list, not the
    first match, so the caller can refuse a body with more than one (the same rule as
    :func:`~spirrow_mindwire.github.reviews.parse_verdict_footer`). ``ref`` is raw and ``sha`` is
    normalised (:func:`normalize_sha`). A line with the mark but without both fields is skipped.
    """
    out: list[tuple[str, str]] = []
    for line in body.splitlines():
        match = _MERGE_SELF_FIELDS_RE.match(line)
        if match:
            out.append((match.group("pr"), normalize_sha(match.group("head"))))
    return out


def is_merge_self_relay(body: str) -> bool:
    """Does ``body`` carry the column-zero :data:`MERGE_SELF_MARK` line a MERGE relay writes?

    Same trust model as :func:`is_merge_wait_relay`: 1b reads only :data:`RELAY_AUTHOR` tails, and
    a forged line can only silence 1b once on a closed / merged PR — it cannot cause a merge."""
    return any(line.startswith(MERGE_SELF_MARK) for line in body.splitlines())


#: Appended (above ``NEXT: <implementer>``) ONLY on the MERGE route. D3 v0.5.1 (Bohr msg-7591,
#: Einstein msg-7592): msg-7580's four steps and five-row table, msg-7582's Observation 1 sentence,
#: and a merge done LOCALLY on a detached HEAD — never ``gh pr merge`` (OBL-MERGE-MECHANISM: denied
#: as a merge-to-main whatever the base, and the denial halts the session), never the local
#: ``develop`` branch, and never ``reset --hard`` / ``--force`` (Tier C history rewrite). Merging
#: the reviewed sha itself is what ``--match-head-commit`` gave the original D3: a push that lands
#: after the review is never merged by this turn. A rejected push leaves only an unreferenced merge
#: commit on a detached HEAD, which no later turn builds on (each starts from a fresh
#: ``origin/develop``). The merge message names the PR (Einstein msg-7592 advisory 1). Like
#: :data:`ADVISORY_SELF_TRIAGE_INSTRUCTION` it must never contain a column-zero ``MERGE-WAIT:`` /
#: ``MERGE-SELF:`` line, an objections sentinel, a verdict footer, or a line that parses as a
#: ``NEXT:`` hand-off — the relay readers re-parse relay bodies (pinned in test_relay_route.py).
#:
#: T-enforce-develop-branch-flow-all-repos design v0.5-v0.8 (Bohr msg-11666 / 11668 / 11670 /
#: 11672, Einstein go msg-11673) replaced the old "report the error to the proposer, never
#: ``NEXT: human``" row 5: a failed merge or push is no longer proof that develop was not updated,
#: so the implementer first re-queries develop and the PR once (table B, evaluated top to bottom so
#: no two classes overlap), retries only on a non-fast-forward rejection while the head is still
#: not contained, and otherwise hands a manual develop merge to the human. The hand-off lines are
#: quoted inline (in backticks, never at column zero) so the relay body never parses as one —
#: tests/test_relay_route.py::test_merge_self_instruction_is_inert_to_every_relay_reader.
#:
#: PR #693 gate round 3 Obj-1: table B's first row is a PR the query positively saw move (OPEN,
#: with another head or another base). It wins over every unknown row, so a retargeted PR goes
#: back to the gate instead of to a manual develop merge; and both manual-merge HUMAN-TASKs make
#: the human re-check OPEN / reviewed head / develop base before merging
#: (tests/test_relay_route.py::test_merge_self_recovery_moved_pr_precedes_every_unknown_row,
#: tests/test_relay_route.py::test_merge_self_manual_merge_requires_pr_identity_check).
MERGE_SELF_INSTRUCTION = (
    "base が自動 merge の許可リスト (develop) にある PR の APPROVE で、CI は緑。human に merge を"
    "頼まず、自分で merge すること。PR とレビューした sha は、上の `MERGE-SELF:` 行の `pr=` と "
    "`head=` を使う。`gh pr merge` は使わない (base によらず main への merge として拒否され、"
    "セッションが止まる)。merge は detached HEAD 上の `git merge` と `git push` で行い、手元の "
    "develop ブランチには触らない。\n"
    "\n"
    "手順:\n"
    "1. `gh pr view <n> --repo <owner/repo> --json state,headRefOid,baseRefName,mergeCommit` "
    "で状態を読み、"
    "表 A の 1〜3 行目に当たればその行に従う。`gh pr view` が失敗した、または結果を読めなかった"
    "場合は merge を実行せず、手順 4 の「結果不明」に従う。\n"
    "2. 1〜3 行目のどれにも当たらない (open で、headRefOid がレビューした sha と一致し、baseRefName"
    " が develop) ときに限り、次の順で merge する:\n"
    "   a. `git status --porcelain` に何か出たら、何も始めずに手順 3 に進む。\n"
    '   b. `git fetch origin "+refs/heads/develop:refs/remotes/origin/develop" '
    '"refs/pull/<n>/head"` を実行し、'
    "`git cat-file -e <レビューした sha>` で sha が取れたかを確かめる。取れていなければ手順 3 に"
    "進む。\n"
    "   c. `git switch --detach origin/develop`\n"
    '   d. `git merge --no-ff <レビューした sha> -m "Merge PR #<n> into develop"`\n'
    "   e. `git push origin HEAD:refs/heads/develop` (force は付けない)。push が通ったら表 A の "
    "4 行目に従う。\n"
    "   どこで止まっても片付けは 2 つだけ: `git rev-parse -q --verify MERGE_HEAD` が通る (conflict"
    " の途中) なら `git merge --abort`、そのあと既定ブランチへ `git switch` で戻る。\n"
    "3. 手順 2 のどこかで止まった、または fetch・merge・push のどれかが失敗した (push の失敗は "
    "remote が更新されなかったことを意味しない) ら、まず次の 4 つを 1 回ずつ実行して状態を照会する"
    " (読むだけで、書き込みはしない):\n"
    '   a. `git fetch origin "+refs/heads/develop:refs/remotes/origin/develop"`\n'
    "   b. `gh pr view` (手順 1 と同じ形) で state、headRefOid、baseRefName を読む\n"
    "   c. `git cat-file -e <レビューした sha>^{commit}`\n"
    "   d. `git merge-base --is-ancestor <レビューした sha> origin/develop` の終了コード "
    "(0 = 含む、1 = 含まない、それ以外 = 判定できない)\n"
    "   結果を表 B で上から順に評価し、最初に当たった行で分類を決める。\n"
    "4. 分類ごとにすること:\n"
    "   - 対象変更: PR は OPEN のままだが、merge しようとした PR ではなくなっている。merge せず、"
    "人への作業も出さずに、表 A の 3 行目に従う (develop の包含が判定できなくても、この分類が"
    "先に決まる)。\n"
    "   - 更新済み: push は失敗に終わったが develop には入っていた、と書き、表 A の 1 行目と同じ"
    "く merge commit を報告して proposer に `NEXT:` で渡す。人への作業は出さない。\n"
    "   - 照会時点で未包含: 失敗が push の non-fast-forward "
    "による拒否で、まだ再試行していなければ、手順 2 の b "
    "から 1 回だけやり直す (再試行はこの場合の 1 回だけ)。それ以外は、「照会時点 (<時刻>) で "
    "origin/develop <sha> は head <sha> を含まず、PR は OPEN」と書き (push が届かなかったとは"
    "書かない)、返信の最後を `HUMAN-TASK: <owner/repo#n> を develop へ手で merge する (merge の"
    "前に、PR が OPEN で head が <sha>・base が develop のままであること、develop に head <sha> "
    "が入っていないことをもう一度確かめ、PR が変わっていれば merge せずこのスレッドで gate に"
    "戻す。head <sha> は gate "
    "APPROVE・CI success 済み。loop の <コマンド> は <分類> で失敗)`、`TIER-C-CHECK: none`、"
    "`NEXT: human` の 3 行にする。\n"
    "   - 結果不明: 「push の結果は不明」と書き、push したかどうかは断定しない。返信の最後を "
    "`HUMAN-TASK: <owner/repo#n> について PR と remote の develop を確かめ、PR が OPEN で head が"
    " <sha>・base が develop のままで、develop に head <sha> が入っていないときに限り develop へ"
    "手で merge する。PR が変わっていれば merge せずこのスレッドで gate に戻す (loop の <コマンド>"
    " は <分類> で失敗し、照会結果から push の成否を確定できなかった)`、"
    "`TIER-C-CHECK: none`、`NEXT: human` の "
    "3 行にする。\n"
    "   人に渡すときの本文には、対象の PR と merge しようとした head の sha、失敗したコマンドと"
    "エラーの分類 (認証・権限・ruleset や hook の拒否・conflict・non-fast-forward・不明) を書く。"
    "値や秘密は書かない。\n"
    "\n"
    "表 A (手順 1 の状態):\n"
    "| 状態 | すること |\n"
    "|---|---|\n"
    "| 1. merge 済み | 既存の merge commit を報告し、proposer に `NEXT:` で渡す |\n"
    "| 2. merge されずに close 済み | 「merge されずに close された。最終 head は <sha>。この"
    "スレッドの作業はこの PR では landing していない」と報告し、proposer に `NEXT:` で渡す |\n"
    "| 3. open で、head がレビューした sha と違う、または baseRefName が develop でない (base が"
    "変わった) | merge せずに報告し、`NEXT: pr-review <PR>` で gate に戻す |\n"
    "| 4. merge に成功 | merge commit を報告し、proposer に `NEXT:` で渡す |\n"
    "\n"
    "表 B (手順 3 の照会。上から順に評価する):\n"
    "| 順 | 条件 | 分類 |\n"
    "|---|---|---|\n"
    "| 1 | `gh pr view` が成功し、PR が OPEN で、headRefOid がレビューした sha と違う、または "
    "baseRefName が develop でない (fetch や祖先判定の成否によらない) | 対象変更 |\n"
    "| 2 | 手順 3 a の fetch が失敗した | 結果不明 |\n"
    "| 3 | `gh pr view` が失敗した、または PR の state を読めない | 結果不明 |\n"
    "| 4 | cat-file が失敗した (head のオブジェクトが無い) | 結果不明 |\n"
    "| 5 | 祖先判定の終了コードが 0 でも 1 でもない | 結果不明 |\n"
    "| 6 | 祖先判定が 0、かつ PR が MERGED | 更新済み |\n"
    "| 7 | 祖先判定が 1、かつ PR が OPEN | 照会時点で未包含 |\n"
    "| 8 | 上のどれにも当たらない組み合わせ (0 と OPEN、1 と MERGED、CLOSED など) | 結果不明 |\n"
    "\n"
    "`TIER-C:` 行は書かないこと (develop への merge は Tier A)。人に渡すのは手順 4 の 2 つの"
    "場合 (照会時点で未包含・結果不明) だけ。"
)

#: Objection-parse statuses that mean "no advisory to triage". ``MISSING`` is here on purpose:
#: an unreadable block is not evidence of an advisory, and the safe direction is the human
#: (msg-4774 table row 2).
_NO_ADVISORY = frozenset({ObjectionParse.EMPTY, ObjectionParse.MISSING})


def carries_advisory(verdict: ReviewEvent, objections: ObjectionParse) -> bool:
    """True iff this is an APPROVE whose objection block parsed to something other than
    ``EMPTY`` / ``MISSING`` — i.e. an APPROVE with (non-blocking) objections attached."""
    return verdict is ReviewEvent.APPROVE and objections not in _NO_ADVISORY


def prior_advisory_approvals(messages: Iterable[tuple[str, str]], pr_ref: str) -> int:
    """How many earlier verdict relays for ``pr_ref`` were an APPROVE carrying advisories.

    ``messages`` is ``(author, body)`` for the design thread. Counted: messages by
    :data:`RELAY_AUTHOR` whose first line is this PR's relay heading, whose verdict footer says
    ``event=APPROVE``, and whose objection block parses to neither ``EMPTY`` nor ``MISSING``.
    REQUEST_CHANGES relays and clean APPROVEs are NOT counted — counting every relay (the
    ``verdict_heads`` shape) would call the first advisory after a fixed REQUEST_CHANGES a
    "second" one and skip the implementer's triage turn (Einstein msg-4773).

    Same trust model as the rest of this module: author filtering is noise rejection, not
    authentication, and a forged record can only raise this count — which routes to the human,
    i.e. makes the loop do less, never more.
    """
    heading = render_relay_heading(pr_ref, None)
    count = 0
    for author, body in messages:
        if author != RELAY_AUTHOR:
            continue
        stripped = body.strip()
        first_line = stripped.splitlines()[0] if stripped else ""
        if first_line != heading and not first_line.startswith(f"{heading} @"):
            continue
        footer = parse_verdict_footer(body)
        if footer is None or footer[1] is not ReviewEvent.APPROVE:
            continue
        if carries_advisory(ReviewEvent.APPROVE, parse_objections(body).status):
            count += 1
    return count


def decide_relay_route(
    verdict: ReviewEvent,
    objections: ObjectionParse,
    prior_advisory_approvals: int | None,
    implementer: str | None,
    base_ref: str | None = None,
    ci_state: CiState | None = None,
) -> RelayRoute:
    """The msg-4774 table extended by msg-7574 D1, and the ONLY place it is evaluated. Pure.

    "auto base" below means ``base_ref in AUTO_MERGE_BASES`` AND ``ci_state is CiState.SUCCESS``.

    Why :data:`AUTO_MERGE_BASES` is a module constant, not a parameter: the MERGE route's payload
    (:data:`MERGE_SELF_INSTRUCTION`) names ``develop`` in every git command, so a route decided
    against any other base would instruct a merge into the wrong branch (PR #503 gate). Widening
    the allow-list therefore means rendering the instruction per base first — the test
    ``test_d1_allow_list_matches_the_instruction_target`` pins the two together.

    ==========================  ========================  =============  ===========
    verdict / objections        prior advisory APPROVEs   base           route
    ==========================  ========================  =============  ===========
    REQUEST_CHANGES             —                         —              implementer
    APPROVE, EMPTY or MISSING   —                         auto base      merge
    APPROVE, EMPTY or MISSING   —                         anything else  human
    APPROVE, anything else      0                         —              implementer
    APPROVE, anything else      None (unread)             —              human
    APPROVE, anything else      ≥ 1                       auto base      merge
    APPROVE, anything else      ≥ 1                       anything else  human
    COMMENT                     —                         —              human
    ==========================  ========================  =============  ===========

    ``prior_advisory_approvals is None`` means the history could not be read. For an
    advisory-carrying APPROVE that routes to the human: it neither starts a triage turn (the count
    that would stop one is unknown) nor merges (the advisories may never have been triaged, and
    :data:`MERGE_SELF_INSTRUCTION` carries no triage step) — PR #503 gate round 2, Fermi msg-7618.
    An APPROVE without advisories needs no triage, so an unread history does not affect its row.
    ``base_ref is None`` (unread), any base outside the allow-list, and any ``ci_state`` other than
    ``SUCCESS`` are "anything else", so every misread fails to the human and a ``main``-bound
    APPROVE is routed exactly as before. No implementer persona fails to the human — there is
    nobody to route to. Relay-post failure is the conductor's fail-safe, not a policy row, and
    stays there (msg-4776 #2).
    """
    if not implementer:
        return RelayRoute.HUMAN
    if verdict is ReviewEvent.REQUEST_CHANGES:
        return RelayRoute.IMPLEMENTER
    if verdict is not ReviewEvent.APPROVE:
        return RelayRoute.HUMAN
    if carries_advisory(verdict, objections):
        if prior_advisory_approvals is None:
            return RelayRoute.HUMAN
        if prior_advisory_approvals == 0:
            return RelayRoute.IMPLEMENTER
    if base_ref is not None and base_ref in AUTO_MERGE_BASES and ci_state is CiState.SUCCESS:
        return RelayRoute.MERGE
    return RelayRoute.HUMAN


# ---- advisory promotion on R6 (T-gate-advisory-approve-pr-review-rejected-by-r6 v0.2) ---------- #
#
# :data:`ADVISORY_SELF_TRIAGE_INSTRUCTION` tells the implementer to hand an advisory-only APPROVE
# back with ``NEXT: pr-review`` and promises "the APPROVE is re-shown and goes on to auto-merge or
# the merge wait". That hand-off is a self-nomination on an already-reviewed head, so admission
# answers R6. Nothing carried out the promise, and R6 went to the human (msg-11074, verimend
# msg-591). The conductor now carries it out on R6 without re-firing the gate (Bohr msg-11438 D1,
# msg-11440 v0.2, which Einstein approved). These helpers are the pure half: the marker the
# promotion note carries and the test for "this relay is an advisory APPROVE still waiting for
# its triage".

#: The two routes a promotion can take, recorded on its marker (v0.2 D3). ``merge`` is the MERGE
#: route (the implementer merges a develop-bound PR); ``merge_wait`` is every other base.
ADVISORY_PROMOTED_MERGE: Final = "merge"
ADVISORY_PROMOTED_MERGE_WAIT: Final = "merge_wait"

_ADVISORY_PROMOTED_RE = re.compile(
    r"<!-- mindwire:advisory-promoted v1 head=([0-9A-Fa-f]{7,40}) route=(merge_wait|merge) -->"
)


def render_advisory_promoted_marker(*, head: str, route: str) -> str:
    """The marker on an R6 promotion note: the head it promoted and the route it took (D3).

    An HTML comment, so it is not a column-zero ``MERGE-WAIT:`` / ``MERGE-SELF:`` line, a verdict
    heading, a verdict footer or a ci-route marker: ``verdict_heads``, ``ci_route_heads`` and
    :func:`prior_advisory_approvals` read nothing from it (pinned in test_advisory_promotion.py).
    """
    if route not in (ADVISORY_PROMOTED_MERGE, ADVISORY_PROMOTED_MERGE_WAIT):
        raise ValueError(f"unknown advisory-promoted route: {route!r}")
    return f"<!-- mindwire:advisory-promoted v1 head={normalize_sha(head)} route={route} -->"


def advisory_promoted_route(body: str, head: str) -> str | None:
    """The route of the promotion marker in ``body`` for ``head``, or ``None`` when it has none.

    A marker naming another head is not this head's promotion: a push moves the head, and the
    new head is gated again (R7), never promoted off the old head's note.
    """
    want = normalize_sha(head)
    for sha, route in _ADVISORY_PROMOTED_RE.findall(body):
        if normalize_sha(sha) == want:
            return str(route)
    return None


def has_advisory_promoted_marker(body: str) -> bool:
    """Does ``body`` carry a promotion marker (:func:`render_advisory_promoted_marker`), any head?

    The head-agnostic read of the same marker :func:`advisory_promoted_route` reads, for a reader
    that has the post but not the head it was written for (the decision material's human stop,
    :mod:`.human_stop`).
    """
    return _ADVISORY_PROMOTED_RE.search(body) is not None


def awaits_advisory_triage(body: str) -> bool:
    """Is ``body`` a verdict relay that sent an advisory APPROVE to the implementer for triage?

    All of: exactly one verdict footer with ``event=APPROVE``; an objection block that parses to
    neither ``EMPTY`` nor ``MISSING`` (:func:`carries_advisory`); and neither a column-zero
    ``MERGE-WAIT:`` nor ``MERGE-SELF:`` line, i.e. not the HUMAN or MERGE route — what is left is
    the IMPLEMENTER route of :func:`decide_relay_route`. The caller checks the heading and the head.
    """
    footer = parse_verdict_footer(body)
    if footer is None or footer[1] is not ReviewEvent.APPROVE:
        return False
    if not carries_advisory(ReviewEvent.APPROVE, parse_objections(body).status):
        return False
    return not is_merge_wait_relay(body) and not is_merge_self_relay(body)


def advisory_promotion_route(
    relay_body: str,
    implementer: str | None,
    base_ref: str | None,
    ci_state: CiState | None,
) -> RelayRoute:
    """The route an R6 advisory promotion of ``relay_body`` takes (v0.2 D1).

    :func:`decide_relay_route` for an APPROVE with this relay's objections and ONE prior advisory
    APPROVE: the row the second advisory APPROVE on the PR takes when the gate is fired again,
    here without firing it. So MERGE needs a base on :data:`AUTO_MERGE_BASES` and CI SUCCESS, and
    everything else, an unread base or CI included, is HUMAN (the merge wait).

    The current ``base_ref`` counts only when it equals the base the promoted verdict was given
    against (its verdict-base marker, :func:`verdict_base`): a verdict reviewed against ``main``
    on a PR since retargeted to ``develop``, or one with no marker, is treated as an unread base
    and goes to the merge wait, never MERGE (PR #693 gate round 1 Obj-1;
    tests/test_verdict_base_key.py::test_promotion_merges_only_on_the_reviewed_base).
    """
    reviewed_base = verdict_base(relay_body)
    return decide_relay_route(
        ReviewEvent.APPROVE,
        parse_objections(relay_body).status,
        1,
        implementer,
        base_ref if base_ref is not None and base_ref == reviewed_base else None,
        ci_state,
    )


__all__ = [
    "ADVISORY_PROMOTED_MERGE",
    "ADVISORY_PROMOTED_MERGE_WAIT",
    "ADVISORY_SELF_TRIAGE_INSTRUCTION",
    "ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP",
    "AUTO_MERGE_BASES",
    "CI_ROUTE_CI_RED",
    "CI_ROUTE_CONFLICT",
    "MERGE_SELF_INSTRUCTION",
    "MERGE_SELF_MARK",
    "MERGE_WAIT_LINE",
    "MERGE_WAIT_MARK",
    "RECEIVING_TERMINAL",
    "RECEIVING_THREAD_PREFIX",
    "RELAY_AUTHOR",
    "CiRouteCause",
    "RelayRoute",
    "admission_heading_pr_ref",
    "advisory_promoted_route",
    "advisory_promotion_route",
    "awaits_advisory_triage",
    "carries_advisory",
    "ci_hold_head",
    "ci_route_entries",
    "ci_route_heads",
    "ci_wait",
    "ci_wait_head",
    "decide_relay_route",
    "has_advisory_promoted_marker",
    "is_merge_self_relay",
    "is_merge_wait_relay",
    "is_receiving_thread",
    "merge_self_fields",
    "mergeable_unknown_since",
    "normalize_sha",
    "prior_advisory_approvals",
    "relay_heading_pr_ref",
    "render_admission_heading",
    "render_advisory_promoted_marker",
    "render_ci_hold_marker",
    "render_ci_route_marker",
    "render_merge_self_line",
    "render_mergeable_unknown_marker",
    "render_relay_heading",
    "render_verdict_base_marker",
    "verdict_base",
    "verdict_heads",
    "verdict_heads_on_base",
]
