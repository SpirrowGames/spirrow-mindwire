"""Resuming the implementer from a PR-gate post left at the head of a thread.

Thread: T-sweep-starves-deep-candidates. Design: Bohr msg-6316 (PR-A) as amended by msg-6318
(four outcomes), after Einstein msg-6317's objection; endorsed by Einstein (msg-6317, final go).

Why this exists
---------------

Carve-out ② (the PR-gate fix relay) used to exist only inside one conductor run: the run that
fired the gate dispatched the implementer straight from the verdict ``fire_pr_review`` returned.
If a run ever ended with the relay (or the R4 ci-route post) still at the head, the next run
handed that head to ``Conductor._route``. Its author is ``pr-gate-relay`` — neither the human nor
the naysayer — so guard (i) redirected it to the human, after a forced naysayer consult. The
implementer was never started (reproduced in msg-6315).

This module lets the next run pick the head up again, but **never on the author name**. The
chatroom accepts any author string (see :mod:`.gate_records`), so trusting ``pr-gate-relay``
here would open guard (i) to anyone who posts under it. What is trusted instead is what GitHub
says now, read back (msg-557: trust the deterministic result, never an author). A forged post
gains nothing: the implementer starts only when the facts that would have started it from a
genuine post are true on the PR's current head.

The four outcomes (msg-6318)
----------------------------

=================  ==========================================  ================================
outcome            when                                        what the conductor does
=================  ==========================================  ================================
``VERIFIED``       the post's SHA is the PR head, and (RC) the  dispatch the implementer
                   gate login's latest review on that SHA is
                   CHANGES_REQUESTED / (R4) the rollup on that
                   SHA is red / (R1c) GitHub still says the
                   head is CONFLICTING
``UNAVAILABLE``    a read failed (network, rate limit, 5xx,    stop ``resume_retry``: post
                   timeout, unparseable answer), or (R1c)      nothing, retry next tick
                   GitHub's mergeable is still UNKNOWN
``STALE``          the post's SHA is not the PR head (a newer   stop ``resume_retry``
                   push the thread has not caught up with)
``CONTRADICTED``   same SHA, but the facts disagree, or a       fall through to ``_route``
                   source needed to check is not wired          (guard (i) → human)
=================  ==========================================  ================================

Only ``VERIFIED`` opens guard (i). ``UNAVAILABLE`` / ``STALE`` are bounded by the existing stall
watchdog (:mod:`.stall`): ``resume_retry`` posts nothing, so the same head is launched again and
counted, and the third launch stands down with a STALLED notice. No retry state is kept here.

Where the PR head comes from (T-gate-resume-private-repo-pat-forbidden-stalls, Bohr msg-7563):
an RC resume reads it from REST ``GET /pulls/{n}`` (:class:`PrHeadSource`) and never reads the
rollup, because a fine-grained PAT is refused the rollup's GraphQL contexts on a private repo; an
R4 resume reads it from the rollup, whose rows it needs anyway. See :func:`verify_resume`.

An R1c post (a ci-route marker whose ``cause`` is ``conflict``,
T-ci-wait-misreads-conflicting-pr-as-no-ci v0.2) is the same record with a different fact behind
it, so it is verified against that fact — ``mergeable == CONFLICTING`` on the same head — and
never against the rollup's colour: a conflicting head's CI may well be green.

The MERGE relay (T-guard-i-blocks-post-merge-readonly-checks)
------------------------------------------------------------

Design: Bohr msg-11390 案 A as revised by msg-11392 (Obj-1-3: ``ALREADY_MERGED``); Einstein's go
on the next post. A MERGE-route relay (carve-out ② / D4: an APPROVE on an auto-merge base with
CI SUCCESS, ``MERGE-SELF:`` line, ``NEXT: <implementer>``) left at the head when its run ended
used to fall to guard (i) like any other ``pr-gate-relay`` head (lexora msg-1315 → msg-1326).
:attr:`ResumeKind.MERGE` picks it up again on the same terms as the RC relay: the relay text only
selects the candidate, and every fact that opens guard (i) is read from GitHub now —

- REST ``GET /pulls/{n}`` (:class:`MergeFactsSource`): open, ``head.sha`` is the relay's head,
  ``base.ref`` is in :data:`~.gate_records.AUTO_MERGE_BASES`;
- the gate login's latest review on that head is ``APPROVED``, and its own body (not the relay's)
  carries exactly one verdict footer ``event=APPROVE`` for that head and an objections block that
  parses to no advisory — stricter than D4, which routes an advisory APPROVE to MERGE after one
  triage turn; a resume of one goes to the human instead;
- the gate's own CI read (``fetch_ci_status``, the input D4 was decided on) is ``SUCCESS`` for
  that head.

Two more outcomes are specific to this kind. A PR GitHub reports merged with ``head.sha`` equal to
the relay's head is :attr:`ResumeOutcome.ALREADY_MERGED`: the implementer woken by the relay
merged it and its run ended before it reported, so the conductor writes the fact and hands to the
proposer instead of starting the implementer again. A merged PR with a different head is
CONTRADICTED. CI ``PENDING`` / ``UNKNOWN`` is UNAVAILABLE (retry, bounded by the watchdog).

Pinned in ``tests/test_gate_resume_merge.py``: ``test_verified_iff_d4_routes_merge_on_the_same_
facts`` (VERIFIED exactly when D4 answers MERGE on the same facts with the history unread),
``test_contradicted`` (each refusal, advisory included), ``test_unavailable``,
``test_stale_when_the_pr_or_ci_head_moved`` and ``test_already_merged_at_the_reviewed_head``.

The advisory-triage relay (T-advisory-approve-relay-not-resumable PR-1)
-----------------------------------------------------------------------

Design: Bohr msg-15130 as revised by msg-15132; Einstein's go on the next post. An advisory
APPROVE sent to the implementer for triage (U3', no ``MERGE-SELF:`` / ``MERGE-WAIT:`` line) left
at the head used to fall to guard (i). :attr:`ResumeKind.ADVISORY_TRIAGE` verifies it on GitHub
(open PR at the relay's head, the gate login's latest review on it ``APPROVED`` with its own
footer and an advisory) and grants a triage turn only: CI, the base and the prior advisory count
are not read, and no merge permission is handed over. After the triage the implementer hands to
``NEXT: pr-review`` and R6 decides the merge, as before.

On VERIFIED the implementer is never handed the chatroom post's text (msg-15132 Obj-1-1): for
REQUEST_CHANGES and ADVISORY_TRIAGE, :func:`resume_trigger_body` rebuilds the instruction from
the verified PR and head, the GitHub review the check read, and the relay writer's fixed tail.

The resume never calls :func:`~spirrow_mindwire.gate_admission.gate_admission`. It only reads the
rollup (R4) or the head and reviews (RC), so resuming after R4 is not counted as a second red on
the head (R5); R5 is still judged on the next ``NEXT: pr-review`` after the implementer's turn.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from ..gate_admission import rollup_is_red
from ..github.client import CiState, ReviewEvent, parse_pr_ref
from ..github.reviews import parse_verdict_footer
from ..identity.normalize import normalize_identity_key
from ..naysayer.pr_review import parse_objections
from .gate_records import (
    ADVISORY_PROMOTED_MERGE,
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    AUTO_MERGE_BASES,
    CI_ROUTE_CONFLICT,
    MERGE_SELF_INSTRUCTION,
    RELAY_AUTHOR,
    admission_heading_pr_ref,
    advisory_promoted_route,
    awaits_advisory_triage,
    carries_advisory,
    ci_route_entries,
    merge_self_fields,
    normalize_sha,
    relay_heading_pr_ref,
    render_merge_self_line,
    render_relay_heading,
    verdict_base,
    verdict_heads,
)
from .handoff import parse_next_token, pr_review_target

if TYPE_CHECKING:
    from ..github.client import CheckRollup, CiStatus, PrMergeFacts, PrRef, ReviewInfo

logger = logging.getLogger(__name__)

#: GitHub's review state for a formal REQUEST_CHANGES.
_CHANGES_REQUESTED = "CHANGES_REQUESTED"
#: GitHub's review state for a formal APPROVE. A same-identity COMMENT fallback is not one.
_APPROVED = "APPROVED"


class ResumeKind(StrEnum):
    """Which PR-gate post the head is."""

    REQUEST_CHANGES = "request_changes"  # (i) a verdict relay whose footer says REQUEST_CHANGES
    CI_ROUTE = "ci_route"  # (ii) the R4 ci-route post (carries the ci-route marker)
    CONFLICT_ROUTE = "conflict_route"  # (iii) the R1c post (ci-route marker, cause=conflict)
    MERGE = "merge"  # (iv) a MERGE-route verdict relay (APPROVE footer + one MERGE-SELF line)
    #: (v) an advisory APPROVE relay sent to the implementer for triage (U3'), no merge lines.
    #: T-advisory-approve-relay-not-resumable PR-1 (Bohr msg-15130 / msg-15132).
    ADVISORY_TRIAGE = "advisory_triage"
    #: (vi) an R6 advisory promotion note with ``route=merge`` (admission heading, promoted marker,
    #: one MERGE-SELF line). T-advisory-approve-relay-not-resumable PR-2 (msg-15283 item 2).
    PROMOTED_MERGE = "promoted_merge"


class ResumeOutcome(StrEnum):
    """The four outcomes of :func:`verify_resume` (msg-6318), plus ``ALREADY_MERGED``.

    ``ALREADY_MERGED`` is reached only by :attr:`ResumeKind.MERGE` (msg-11392 Obj-1-3).
    """

    VERIFIED = "verified"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    CONTRADICTED = "contradicted"
    ALREADY_MERGED = "already_merged"


@dataclass(frozen=True, kw_only=True, slots=True)
class ResumeCandidate:
    """A head that may resume the implementer, pending :func:`verify_resume`."""

    kind: ResumeKind
    pr: PrRef
    head_sha: str  # normalised; the SHA the post was about


@dataclass(frozen=True, kw_only=True, slots=True)
class ResumeCheck:
    """What :func:`verify_resume` found. ``detail`` is for the log line, never parsed."""

    outcome: ResumeOutcome
    detail: str
    pr_head: str | None = None
    #: The merge commit GitHub reports; set only on ``ALREADY_MERGED`` (``None`` if it gave none).
    merge_commit: str | None = None
    #: The gate login's latest GitHub review body on the head, as read by the check; set only on
    #: a VERIFIED REQUEST_CHANGES / ADVISORY_TRIAGE check. :func:`resume_trigger_body` builds the
    #: implementer's instruction from it instead of from the chatroom post (msg-15132 Obj-1-1).
    review_body: str | None = None


class ReviewSource(Protocol):
    """The one read the RC resume needs: every submitted review on a PR.

    Must RAISE when the reviews could not be read. An empty list means "read, and there are
    none", which is CONTRADICTED; a failed read is UNAVAILABLE. The fail-soft
    ``GitHubClient.fetch_pr_reviews`` collapses the two and must not be used here; the real
    client's ``fetch_pr_reviews_strict`` has this contract.
    """

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]: ...


class PrHeadSource(Protocol):
    """The PR's current head SHA, read without the rollup (msg-7563 修正 1; Einstein's advisory).

    A protocol of its own rather than a third method on :class:`ReviewSource`: the head is PR
    metadata, not review state (interface segregation). The loop's per-call source implements
    both with one token, so the head and the reviews are still read through the credential the
    gate itself uses.

    Must RAISE when the head could not be read (UNAVAILABLE). The real client's
    ``fetch_pr_head_sha_strict`` reads REST ``GET /pulls/{n}`` ``head.sha``, which a
    fine-grained PAT can read on a private repo where the GraphQL rollup contexts are refused.
    """

    async def fetch_pr_head_sha_strict(self, pr: PrRef) -> str: ...


class MergeFactsSource(Protocol):
    """The two reads a MERGE resume needs besides the reviews (T-guard-i-blocks-post-merge-...).

    ``fetch_pr_merge_facts_strict`` must RAISE when the PR could not be read (UNAVAILABLE); the
    real client reads REST ``GET /pulls/{n}``. ``fetch_ci_status`` is the gate's own CI read — the
    one whose ``state`` D4 routed on — and answers ``UNKNOWN`` rather than raising when it cannot
    read; a raise is still treated as UNAVAILABLE.
    """

    async def fetch_pr_merge_facts_strict(self, pr: PrRef) -> PrMergeFacts: ...

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus: ...


class RollupSource(Protocol):
    """Structural twin of ``core.CheckRollupSource`` (``None`` = could not read)."""

    async def fetch_check_rollup(self, pr: PrRef) -> CheckRollup | None: ...


def resume_candidate(*, author: str, body: str, names_implementer: bool) -> ResumeCandidate | None:
    """Is this head a PR-gate post the implementer may be resumed from? ``None`` = no.

    All of: authored by :data:`~.gate_records.RELAY_AUTHOR`; its handoff names the implementer
    (``names_implementer``, resolved by the caller through the roster); and either (i) a relay
    heading plus exactly one verdict footer with ``event=REQUEST_CHANGES``, or (ii) an admission
    heading plus exactly one ci-route marker — :attr:`ResumeKind.CONFLICT_ROUTE` when its
    ``cause`` is ``conflict``, :attr:`ResumeKind.CI_ROUTE` otherwise. The author test is noise
    rejection only — what opens guard (i) is :func:`verify_resume`, never this function. A
    STALLED or other notice under the same author ends ``NEXT: human`` and is rejected by
    ``names_implementer``.

    (iii) :attr:`ResumeKind.MERGE` (T-guard-i-blocks-post-merge-readonly-checks): a relay heading,
    exactly one verdict footer with ``event=APPROVE``, and exactly one column-zero
    ``MERGE-SELF: pr= head=`` line whose PR is the heading's and whose head is the footer's. An
    APPROVE relay without that line that is not (iv) below (a merge wait) is not a candidate.

    (iv) :attr:`ResumeKind.ADVISORY_TRIAGE` (T-advisory-approve-relay-not-resumable PR-1): a relay
    heading, exactly one verdict footer with ``event=APPROVE``, no ``MERGE-SELF:`` line, and
    :func:`~.gate_records.awaits_advisory_triage` true (an advisory, no ``MERGE-WAIT:`` /
    ``MERGE-SELF:`` line). Its resume hands a triage turn only, never a merge permission.
    """
    if author != RELAY_AUTHOR or not names_implementer:
        return None
    raw_ref = relay_heading_pr_ref(body)
    if raw_ref is not None:
        footer = parse_verdict_footer(body)
        pr = parse_pr_ref(raw_ref)
        if footer is None or pr is None:
            return None
        sha = normalize_sha(footer[0])
        if not sha:
            return None
        if footer[1] is ReviewEvent.REQUEST_CHANGES:
            return ResumeCandidate(kind=ResumeKind.REQUEST_CHANGES, pr=pr, head_sha=sha)
        if footer[1] is ReviewEvent.APPROVE:
            if awaits_advisory_triage(body):
                return ResumeCandidate(kind=ResumeKind.ADVISORY_TRIAGE, pr=pr, head_sha=sha)
            return _merge_candidate(body, pr, sha)
        return None
    raw_ref = admission_heading_pr_ref(body)
    if raw_ref is not None:
        promoted = _promoted_merge_candidate(body, raw_ref)
        if promoted is not None:
            return promoted
        entries = ci_route_entries([body])
        pr = parse_pr_ref(raw_ref)
        if pr is None or len(entries) != 1:
            return None
        head, cause = next(iter(entries))
        kind = ResumeKind.CONFLICT_ROUTE if cause == CI_ROUTE_CONFLICT else ResumeKind.CI_ROUTE
        return ResumeCandidate(kind=kind, pr=pr, head_sha=head)
    return None


def find_triaged_relay(
    messages: list[dict[str, Any]],
    *,
    pr_ref: str,
    head: str,
    base: str | None,
    nomination: dict[str, Any],
    implementer: str | None,
) -> dict[str, Any] | None:
    """The advisory-triage relay ``nomination`` handed back, or ``None`` (msg-15132, PR-2 item 1).

    The one definition of "triaged" that the R6 promotion
    (``Conductor._post_already_reviewed_note``) and the PROMOTED_MERGE resume share.
    ``messages`` are oldest first; they are read newest first, and the first of these for
    ``head`` decides:

    * an advisory promotion note for ``head`` whose admission heading names ``pr_ref``, or that
      has no readable heading (fail-closed) → ``None`` (a PR's head is promoted at most once);
      a note naming another PR is skipped;
    * a ``pr-gate-relay`` verdict relay on ``head`` (and on ``base`` when ``base`` is read) whose
      relay heading names ``pr_ref`` on its full ``owner/repo#number`` → that relay, if it came
      before ``nomination``, awaits advisory triage
      (:func:`~.gate_records.awaits_advisory_triage`), and its ``NEXT:`` names the nomination's
      author, who is also ``implementer`` (ADR-11 keys); else ``None``.

    A relay on the same head and base for another PR is skipped, and the nomination's own
    ``NEXT: pr-review <ref>`` must name ``pr_ref`` too, so a triage of PR A never promotes or
    resumes PR B (tests/test_gate_resume_promoted.py::
    test_a_triage_of_another_pr_on_the_same_head_is_not_found).
    """
    target = parse_pr_ref(pr_ref)
    if target is None or not implementer:
        return None
    nominated = pr_review_target(str(nomination.get("content", "")))
    if nominated is None or nominated != target.slug:
        return None
    author = normalize_identity_key(str(nomination.get("author", "")))
    if not author or normalize_identity_key(implementer) != author:
        return None
    sha = normalize_sha(head)
    nomination_id = str(nomination.get("msg_id", ""))
    seen_nomination = False
    for msg in reversed(messages):
        if nomination_id and str(msg.get("msg_id", "")) == nomination_id:
            seen_nomination = True
        if str(msg.get("author", "")) != RELAY_AUTHOR:
            continue
        body = str(msg.get("content", ""))
        if advisory_promoted_route(body, sha) is not None:
            # A promotion note is matched on its admission heading too, so B's promotion on a
            # shared head never suppresses A's triage. A note with no readable heading (legacy,
            # or forged) cannot be ruled out as the target's own, so it fails closed and still
            # suppresses (tests/test_gate_resume_promoted.py::
            # test_another_prs_promotion_on_the_same_head_does_not_suppress and
            # test_a_head_already_promoted_is_not_found_again).
            note_ref = admission_heading_pr_ref(body)
            note_pr = parse_pr_ref(note_ref) if note_ref is not None else None
            if note_pr is None or note_pr.slug == target.slug:
                return None
            continue
        if sha not in verdict_heads([body]):
            continue
        if base is not None and verdict_base(body) != base:
            continue
        heading = relay_heading_pr_ref(body)
        relay_pr = parse_pr_ref(heading) if heading is not None else None
        if relay_pr is None or relay_pr.slug != target.slug:
            continue
        if not seen_nomination or not awaits_advisory_triage(body):
            return None
        named = parse_next_token(body)
        if named is None or normalize_identity_key(named) != author:
            return None
        return msg
    return None


def _promoted_merge_candidate(body: str, raw_ref: str) -> ResumeCandidate | None:
    """The PROMOTED_MERGE candidate of an admission post, or ``None`` (msg-15283 item 2).

    Exactly one column-zero ``MERGE-SELF:`` line naming the heading's PR, and the R6 promotion
    marker for that head with ``route=merge``. The text only selects; :func:`verify_resume`
    decides.
    """
    pr = parse_pr_ref(raw_ref)
    fields = merge_self_fields(body)
    if pr is None or len(fields) != 1:
        return None
    line_ref, head = fields[0]
    line_pr = parse_pr_ref(line_ref)
    if line_pr is None or line_pr.slug != pr.slug or not head:
        return None
    if advisory_promoted_route(body, head) != ADVISORY_PROMOTED_MERGE:
        return None
    return ResumeCandidate(kind=ResumeKind.PROMOTED_MERGE, pr=pr, head_sha=head)


def _merge_candidate(body: str, pr: PrRef, footer_sha: str) -> ResumeCandidate | None:
    """The MERGE candidate of an APPROVE relay, or ``None`` (see :func:`resume_candidate`)."""
    fields = merge_self_fields(body)
    if len(fields) != 1:
        return None
    raw_ref, head = fields[0]
    line_pr = parse_pr_ref(raw_ref)
    if line_pr is None or line_pr.slug != pr.slug or head != footer_sha:
        return None
    return ResumeCandidate(kind=ResumeKind.MERGE, pr=pr, head_sha=head)


def _latest_gate_review(reviews: list[ReviewInfo], *, login: str, sha: str) -> ReviewInfo | None:
    """The gate login's most recent review on ``sha``; list order breaks submitted_at ties."""
    mine = [
        r for r in reviews if r.login == login and r.commit_id and normalize_sha(r.commit_id) == sha
    ]
    if not mine:
        return None
    # ``max`` keeps the first maximum; reverse so the LATER entry wins a tie.
    return max(reversed(mine), key=lambda r: r.submitted_at or "")


async def verify_resume(
    candidate: ResumeCandidate,
    *,
    rollup_source: RollupSource | None,
    review_source: ReviewSource | None,
    review_login: str,
    head_source: PrHeadSource | None = None,
    merge_source: MergeFactsSource | None = None,
    history: list[dict[str, Any]] | None = None,
    implementer: str | None = None,
) -> ResumeCheck:
    """Read GitHub and sort ``candidate`` into one of the four outcomes. Never raises.

    A :attr:`ResumeKind.PROMOTED_MERGE` candidate also needs ``history`` (the thread's messages
    before the promotion note, oldest first, its last one the implementer's hand-back) and
    ``implementer``; see :func:`_verify_merge`.

    The two merge kinds, :attr:`ResumeKind.MERGE` and :attr:`ResumeKind.PROMOTED_MERGE`, read
    ``merge_source`` and ``review_source`` only (see :func:`_verify_merge`, whose merged check
    comes first), and they are the only kinds that can come back ``ALREADY_MERGED``
    (tests/test_gate_resume_merge.py::test_already_merged_at_the_reviewed_head,
    tests/test_gate_resume_promoted.py::test_promoted_already_merged_at_the_reviewed_head).

    The two kinds read the PR head from different places (T-gate-resume-private-repo-pat-
    forbidden-stalls, Bohr msg-7563 修正 1 / 修正 2):

    - **REQUEST_CHANGES** reads it from ``head_source`` (REST ``GET /pulls/{n}`` ``head.sha``)
      and never touches the rollup. The RC check needs only "is the relay's SHA still the head?"
      and "is the gate login's latest review on it CHANGES_REQUESTED?"; the rollup's GraphQL
      ``statusCheckRollup.contexts`` is refused to a fine-grained PAT on a private repo, which
      made every RC resume there UNAVAILABLE until the stall watchdog fired.
    - **CI_ROUTE** reads it from the rollup, as before: it needs the rollup's rows anyway
      (:func:`~spirrow_mindwire.gate_admission.rollup_is_red`, the same judgement admission R4
      made). Where the rollup is unreadable, R4 never posts a ci-route, so no such head exists.

    A missing source is CONTRADICTED, not UNAVAILABLE: it is configuration, and retrying cannot
    fix it (msg-6318).
    """
    if candidate.kind in (ResumeKind.CI_ROUTE, ResumeKind.CONFLICT_ROUTE):
        return await _verify_ci_route(candidate, rollup_source)
    if candidate.kind is ResumeKind.ADVISORY_TRIAGE:
        return await _verify_advisory_triage(
            candidate,
            merge_source=merge_source,
            review_source=review_source,
            review_login=review_login,
        )
    if candidate.kind in (ResumeKind.MERGE, ResumeKind.PROMOTED_MERGE):
        return await _verify_merge(
            candidate,
            merge_source=merge_source,
            review_source=review_source,
            review_login=review_login,
            history=history,
            implementer=implementer,
        )
    return await _verify_request_changes(
        candidate,
        head_source=head_source,
        review_source=review_source,
        review_login=review_login,
    )


async def _verify_ci_route(
    candidate: ResumeCandidate, rollup_source: RollupSource | None
) -> ResumeCheck:
    if rollup_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="rollup_source_not_wired")
    try:
        rollup = await rollup_source.fetch_check_rollup(candidate.pr)
    except Exception as exc:  # a source that raises is a failed read, never a verdict
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail=f"rollup: {exc!r}")
    if rollup is None:
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail="rollup unread")
    pr_head = normalize_sha(rollup.head_sha)
    if pr_head != candidate.head_sha:
        return ResumeCheck(outcome=ResumeOutcome.STALE, detail="head moved", pr_head=pr_head)
    if candidate.kind is ResumeKind.CONFLICT_ROUTE:
        if rollup.head_conflicting is True:
            return ResumeCheck(
                outcome=ResumeOutcome.VERIFIED, detail="head conflicting", pr_head=pr_head
            )
        if rollup.head_conflicting is None:
            # GitHub's mergeable is UNKNOWN (still recomputing): that is an observation that
            # cannot yet verify the dispatch, not evidence the conflict cleared — retry quietly.
            return ResumeCheck(
                outcome=ResumeOutcome.UNAVAILABLE, detail="mergeable unknown", pr_head=pr_head
            )
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="head_not_conflicting", pr_head=pr_head
        )
    if rollup_is_red(rollup.rows):
        return ResumeCheck(outcome=ResumeOutcome.VERIFIED, detail="rollup red", pr_head=pr_head)
    return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="rollup_not_red", pr_head=pr_head)


async def _verify_request_changes(
    candidate: ResumeCandidate,
    *,
    head_source: PrHeadSource | None,
    review_source: ReviewSource | None,
    review_login: str,
) -> ResumeCheck:
    if review_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="review_source_not_wired")
    if head_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="head_source_not_wired")
    try:
        raw_head = await head_source.fetch_pr_head_sha_strict(candidate.pr)
    except Exception as exc:  # a source that raises is a failed read, never a verdict
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail=f"head: {exc!r}")
    pr_head = normalize_sha(raw_head)
    if not pr_head:
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail="head: empty head.sha")
    if pr_head != candidate.head_sha:
        return ResumeCheck(outcome=ResumeOutcome.STALE, detail="head moved", pr_head=pr_head)
    try:
        reviews = await review_source.fetch_pr_reviews_strict(candidate.pr)
    except Exception as exc:
        return ResumeCheck(
            outcome=ResumeOutcome.UNAVAILABLE, detail=f"reviews: {exc!r}", pr_head=pr_head
        )
    latest = _latest_gate_review(reviews, login=review_login, sha=candidate.head_sha)
    if latest is None:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="no_gate_review_on_head", pr_head=pr_head
        )
    if latest.state != _CHANGES_REQUESTED:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail=f"latest_gate_review_is_{latest.state.lower() or 'unknown'}",
            pr_head=pr_head,
        )
    return ResumeCheck(
        outcome=ResumeOutcome.VERIFIED,
        detail="changes requested",
        pr_head=pr_head,
        review_body=latest.body or "",
    )


async def _verify_advisory_triage(
    candidate: ResumeCandidate,
    *,
    merge_source: MergeFactsSource | None,
    review_source: ReviewSource | None,
    review_login: str,
) -> ResumeCheck:
    """The ADVISORY_TRIAGE resume (Bohr msg-15130 PR-1, msg-15132). GitHub only, in order:

    1. the PR (REST ``GET /pulls/{n}``): unreadable or empty head → UNAVAILABLE; merged or closed
       → CONTRADICTED; open with another head → STALE;
    2. the gate login's latest review on the head: ``APPROVED``, its own body's footer
       ``event=APPROVE`` on this head, and its own body carrying an advisory — else CONTRADICTED.

    CI, the base and the prior advisory count are not read: the triage route is decided by none
    of them, and this resume grants a triage turn only — no merge permission
    (tests/test_gate_resume_triage.py::test_the_trigger_never_carries_a_merge_line).
    """
    if merge_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="merge_source_not_wired")
    if review_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="review_source_not_wired")
    try:
        facts = await merge_source.fetch_pr_merge_facts_strict(candidate.pr)
    except Exception as exc:  # a source that raises is a failed read, never a verdict
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail=f"pr: {exc!r}")
    pr_head = normalize_sha(facts.head_sha)
    if not pr_head:
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail="pr: empty head.sha")
    if facts.merged:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="merged", pr_head=pr_head)
    if facts.state != "open":
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="closed_unmerged", pr_head=pr_head
        )
    if pr_head != candidate.head_sha:
        return ResumeCheck(outcome=ResumeOutcome.STALE, detail="head moved", pr_head=pr_head)
    try:
        reviews = await review_source.fetch_pr_reviews_strict(candidate.pr)
    except Exception as exc:
        return ResumeCheck(
            outcome=ResumeOutcome.UNAVAILABLE, detail=f"reviews: {exc!r}", pr_head=pr_head
        )
    latest = _latest_gate_review(reviews, login=review_login, sha=candidate.head_sha)
    if latest is None:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="no_gate_review_on_head", pr_head=pr_head
        )
    if latest.state != _APPROVED:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail=f"latest_gate_review_is_{latest.state.lower() or 'unknown'}",
            pr_head=pr_head,
        )
    review_body = latest.body or ""
    footer = parse_verdict_footer(review_body)
    if (
        footer is None
        or footer[1] is not ReviewEvent.APPROVE
        or normalize_sha(footer[0]) != candidate.head_sha
    ):
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail="gate_review_footer_mismatch",
            pr_head=pr_head,
        )
    if not carries_advisory(ReviewEvent.APPROVE, parse_objections(review_body).status):
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail="gate_review_carries_no_advisory",
            pr_head=pr_head,
        )
    return ResumeCheck(
        outcome=ResumeOutcome.VERIFIED,
        detail="approved with advisory",
        pr_head=pr_head,
        review_body=review_body,
    )


def _quoted(text: str) -> str:
    """``text`` as a Markdown quote: every line starts ``> ``, so no line is column-zero."""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


#: The fixed line a rebuilt resume trigger carries after its heading (msg-15132 Obj-1-1).
REBUILT_TRIGGER_NOTE = (
    "(再開: GitHub の gate review を読み直して組み立てた指示。元の投稿の本文は使っていない)"
)


def resume_trigger_body(
    candidate: ResumeCandidate, check: ResumeCheck, implementer: str
) -> str | None:
    """The instruction a VERIFIED resume hands the implementer, rebuilt from verified facts.

    msg-15132 Obj-1-1: the chatroom post at the head is unauthenticated, so its text never
    reaches the implementer as the instruction. The body is rebuilt from the candidate's PR and
    head, the gate review GitHub returned to the check (``check.review_body``, posted by the
    gate login), a fixed instruction and ``NEXT: <implementer>``. The review body is quoted
    line by line (Einstein's go, advisory 2), so a ``MERGE-SELF:`` / ``NEXT:`` line it quotes
    is never column-zero in the trigger (tests/test_gate_resume_triage.py::
    test_a_control_line_quoted_in_the_review_stays_quoted).

    MERGE and PROMOTED_MERGE (PR-2 item 4) are rebuilt as ``render_merge_self_line``, then
    :data:`~.gate_records.MERGE_SELF_INSTRUCTION`, then ``NEXT: <implementer>``
    (tests/test_gate_resume_promoted.py::test_merge_triggers_are_rebuilt).

    ``None`` for the kinds this does not cover (CI_ROUTE, CONFLICT_ROUTE: their instruction
    is written by admission), or a REQUEST_CHANGES / ADVISORY_TRIAGE check with no review
    body — the caller then keeps the post as the trigger, as before.
    """
    if check.outcome is not ResumeOutcome.VERIFIED:
        return None
    if candidate.kind in (ResumeKind.MERGE, ResumeKind.PROMOTED_MERGE):
        # msg-15283 item 4: the verified PR and head, the fixed merge instruction, the handoff.
        return "\n\n".join(
            [
                render_merge_self_line(candidate.pr.slug, candidate.head_sha),
                MERGE_SELF_INSTRUCTION,
                f"NEXT: {implementer}",
            ]
        )
    if check.review_body is None:
        return None
    # The fixed tails are the relay writer's own (``orchestrator`` U3'): the triage instruction
    # for an advisory APPROVE, nothing but the handoff for a REQUEST_CHANGES.
    if candidate.kind is ResumeKind.ADVISORY_TRIAGE:
        tail = [ADVISORY_SELF_TRIAGE_INSTRUCTION]
    elif candidate.kind is ResumeKind.REQUEST_CHANGES:
        tail = []
    else:
        return None
    parts = [
        render_relay_heading(candidate.pr.slug, candidate.head_sha),
        REBUILT_TRIGGER_NOTE,
        _quoted(check.review_body),
        *tail,
        f"NEXT: {implementer}",
    ]
    return "\n\n".join(parts)


async def _verify_merge(
    candidate: ResumeCandidate,
    *,
    merge_source: MergeFactsSource | None,
    review_source: ReviewSource | None,
    review_login: str,
    history: list[dict[str, Any]] | None = None,
    implementer: str | None = None,
) -> ResumeCheck:
    """The MERGE resume (Bohr msg-11390 案 A, msg-11392). Order matters, and is:

    1. the PR (one REST read): merged → ``ALREADY_MERGED`` if its head is the relay's, else
       CONTRADICTED; closed unmerged → CONTRADICTED; open with another head → STALE; a base off
       :data:`~.gate_records.AUTO_MERGE_BASES` → CONTRADICTED;
    2. the gate login's latest review on the head: ``APPROVED``, with its own body's footer
       ``event=APPROVE`` on this head and no advisory — anything else CONTRADICTED;
    3. the gate's CI read on the head: SUCCESS → VERIFIED; FAILURE → CONTRADICTED; PENDING /
       UNKNOWN → UNAVAILABLE; a CI head other than the relay's → STALE.

    The merged check comes first so a PR the implementer already merged is never judged by the
    open-PR rules (its base, reviews and CI no longer decide anything).

    PROMOTED_MERGE (T-advisory-approve-relay-not-resumable PR-2, msg-15283 items 2-3) takes the
    same steps, except step 2's "no advisory": the advisory was triaged, and that is read again
    instead of trusted — :func:`find_triaged_relay` must still find, in ``history`` on this
    head and base, the relay the implementer handed back for this PR, and the objections of
    that relay and of the GitHub review must both parse to a non-empty advisory and be equal.
    Anything else is CONTRADICTED, which goes to the human as before
    (tests/test_gate_resume_promoted.py::test_promoted_contradicted).
    """
    promoted = candidate.kind is ResumeKind.PROMOTED_MERGE
    if merge_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="merge_source_not_wired")
    if review_source is None:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="review_source_not_wired")
    try:
        facts = await merge_source.fetch_pr_merge_facts_strict(candidate.pr)
    except Exception as exc:  # a source that raises is a failed read, never a verdict
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail=f"pr: {exc!r}")
    pr_head = normalize_sha(facts.head_sha)
    if not pr_head:
        return ResumeCheck(outcome=ResumeOutcome.UNAVAILABLE, detail="pr: empty head.sha")
    if facts.merged:
        if pr_head == candidate.head_sha:
            return ResumeCheck(
                outcome=ResumeOutcome.ALREADY_MERGED,
                detail="merged at reviewed head",
                pr_head=pr_head,
                merge_commit=facts.merge_commit_sha,
            )
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="merged_at_other_head", pr_head=pr_head
        )
    if facts.state != "open":
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="closed_unmerged", pr_head=pr_head
        )
    if pr_head != candidate.head_sha:
        return ResumeCheck(outcome=ResumeOutcome.STALE, detail="head moved", pr_head=pr_head)
    if facts.base_ref not in AUTO_MERGE_BASES:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="base_not_auto_merge", pr_head=pr_head
        )
    try:
        reviews = await review_source.fetch_pr_reviews_strict(candidate.pr)
    except Exception as exc:
        return ResumeCheck(
            outcome=ResumeOutcome.UNAVAILABLE, detail=f"reviews: {exc!r}", pr_head=pr_head
        )
    latest = _latest_gate_review(reviews, login=review_login, sha=candidate.head_sha)
    if latest is None:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED, detail="no_gate_review_on_head", pr_head=pr_head
        )
    if latest.state != _APPROVED:
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail=f"latest_gate_review_is_{latest.state.lower() or 'unknown'}",
            pr_head=pr_head,
        )
    review_body = latest.body or ""
    footer = parse_verdict_footer(review_body)
    if (
        footer is None
        or footer[1] is not ReviewEvent.APPROVE
        or normalize_sha(footer[0]) != candidate.head_sha
    ):
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail="gate_review_footer_mismatch",
            pr_head=pr_head,
        )
    if promoted:
        refused = _promoted_refusal(
            candidate, review_body, facts.base_ref, history or [], implementer
        )
        if refused is not None:
            return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail=refused, pr_head=pr_head)
    elif carries_advisory(ReviewEvent.APPROVE, parse_objections(review_body).status):
        return ResumeCheck(
            outcome=ResumeOutcome.CONTRADICTED,
            detail="gate_review_carries_advisory",
            pr_head=pr_head,
        )
    try:
        ci = await merge_source.fetch_ci_status(candidate.pr)
    except Exception as exc:
        return ResumeCheck(
            outcome=ResumeOutcome.UNAVAILABLE, detail=f"ci: {exc!r}", pr_head=pr_head
        )
    ci_head = normalize_sha(ci.head_sha or "")
    if ci_head and ci_head != candidate.head_sha:
        return ResumeCheck(outcome=ResumeOutcome.STALE, detail="ci head moved", pr_head=ci_head)
    if ci.state is CiState.SUCCESS and ci_head:
        return ResumeCheck(
            outcome=ResumeOutcome.VERIFIED, detail="approved, ci green", pr_head=pr_head
        )
    if ci.state is CiState.FAILURE:
        return ResumeCheck(outcome=ResumeOutcome.CONTRADICTED, detail="ci_failure", pr_head=pr_head)
    return ResumeCheck(
        outcome=ResumeOutcome.UNAVAILABLE,
        detail=f"ci {ci.state.value.lower()}",
        pr_head=pr_head,
    )


def _promoted_refusal(
    candidate: ResumeCandidate,
    review_body: str,
    base: str,
    history: list[dict[str, Any]],
    implementer: str | None,
) -> str | None:
    """Why a PROMOTED_MERGE is refused, or ``None`` when the triage reads again (items 2-3)."""
    if not history:
        return "no_history"
    relay = find_triaged_relay(
        history,
        pr_ref=candidate.pr.slug,
        head=candidate.head_sha,
        base=base,
        nomination=history[-1],
        implementer=implementer,
    )
    if relay is None:
        return "triaged_relay_not_found"
    on_github = parse_objections(review_body)
    in_relay = parse_objections(str(relay.get("content", "")))
    if not carries_advisory(ReviewEvent.APPROVE, on_github.status) or not carries_advisory(
        ReviewEvent.APPROVE, in_relay.status
    ):
        return "objections_unparsed_or_empty"
    if not on_github.objections or on_github.objections != in_relay.objections:
        return "objections_differ"
    return None


def log_resume_check(candidate: ResumeCandidate, check: ResumeCheck) -> None:
    """The three WARN lines msg-6316 / msg-6318 name, and an INFO line on VERIFIED."""
    pr = candidate.pr.slug
    if check.outcome is ResumeOutcome.VERIFIED:
        logger.info(
            "conductor.gate_resume.verified pr=%s kind=%s sha=%s",
            pr,
            candidate.kind.value,
            candidate.head_sha,
        )
    elif check.outcome is ResumeOutcome.STALE:
        logger.warning(
            "conductor.gate_resume.stale pr=%s relay_sha=%s pr_head=%s",
            pr,
            candidate.head_sha,
            check.pr_head,
        )
    elif check.outcome is ResumeOutcome.ALREADY_MERGED:
        logger.info(
            "conductor.gate_resume.already_merged pr=%s sha=%s merge_commit=%s",
            pr,
            candidate.head_sha,
            check.merge_commit,
        )
    elif check.outcome is ResumeOutcome.UNAVAILABLE:
        logger.warning("conductor.gate_resume.unavailable pr=%s err=%s", pr, check.detail)
    else:
        logger.warning(
            "conductor.gate_resume.unverified pr=%s reason=%s sha=%s",
            pr,
            check.detail,
            candidate.head_sha,
        )


__all__ = [
    "MergeFactsSource",
    "PrHeadSource",
    "ResumeCandidate",
    "ResumeCheck",
    "ResumeKind",
    "ResumeOutcome",
    "ReviewSource",
    "RollupSource",
    "find_triaged_relay",
    "log_resume_check",
    "resume_candidate",
    "resume_trigger_body",
    "verify_resume",
]
