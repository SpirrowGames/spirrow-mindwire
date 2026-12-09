"""Pre-gate CI-wait admission: may the PR gate be invoked now, and if not who?

This module is the mindwire-side landing for T-operator-board design v0.3.1 §A
(the current-conductor version of ``R-CI-WAIT``). It answers exactly one
question for every ``NEXT: pr-review <ref>`` handoff:

    "Given the CI rollup for the PR's current head, may the PR-gate fire on
    this tick? If not, who is next?"

It is the same primitive the future operator-board's ``reconcile.py`` will call
from a ``gate`` column tick — extracted into a stand-alone pure function so the
two call sites (the current conductor and the future board) cannot drift, just
as :mod:`spirrow_mindwire.routing`'s ``guard_proposer_to_implementer`` is the
single source for guard (i).

Why the function is shaped this way
-----------------------------------

*Statelessness (design §A-2).* The conductor and the future operator both use
GitHub as the state store — the wait budget's reference timestamp is derived
from the rollup itself, never from a mindwire-side counter or ``next_at``
file. Two consequences fall out for free: (a) ``head`` moving replaces the
whole input, so head-skip is a *property* of the function, not a feature; and
(b) a second node running the same tick reaches the same admission without a
shared cache. The trade — one extra ``gh`` read per tick — is deliberate and
sized in §A-2.

*Signature-level enforcement of the boundary (design §B-2, INV-CI-2 改).* The
function takes ``rollup``, ``head_sha``, ``head_committed_date``, ``now``,
``nomination_is_self``, ``verdict_heads``, ``implementer_routed_heads``,
``head_conflicting``, ``mergeable_unknown_since`` — and no
``verdict``. Reading the PR-gate verdict content is therefore *structurally*
out of reach here. That is the invariant PR-review msg-2554 asked for by
name: carve-out ② (the PR-gate verdict relay) cannot be re-expressed inside
this function even by accident, because there is no verdict input to
re-express with. A dedicated signature test in
:mod:`tests.test_gate_admission` pins that absence so a future refactor
cannot silently re-open the door. The signature is the enforcement; the test
is the early warning.

*Total time-clock (design §A-1 / §A-2 / §A-4).* The completion and colour
judgements read ``status`` and ``conclusion`` only — they NEVER consult a
timestamp — so a queued check with ``started_at=None`` cannot crash the
concluded/red logic. The wait-clock lives in :func:`ci_clock_start`, which is
a total function: it uses ``started_at ?? created_at`` per check, and if every
check has both null, it falls back to the head commit's ``committed_date``.
The two clocks carry different caps (:data:`CAP_CHECK` = 6 h, :data:`CAP_NOCLOCK`
= 12 h) and the escalation string names which clock it used, so a false-early
escalation (the only direction the ``committed_date`` fallback can err in — an
old commit that was pushed today) is distinguishable at the escalation point.

The admission table (R0 / R1a / R1b / R2-R7)
--------------------------------------------

Numbered as in design v0.3.1 §A-3, with R0-OVERRIDE and the R1a / R1b split
added in v0.3.2 to address PR-review msg-(gate) BLOCKING-1 (empty-rollup race
on GitHub Actions startup latency) and BLOCKING-2 (operator override trapped
by R3 / R5 escalations). The ``rule`` field on :class:`AdmissionResult`
carries the ID for auditability and metrics.

* **R0-OVERRIDE** — ``nomination_is_self`` is ``False``. ``INVOKE``. Any handoff
  not authored by the conductor's own pr-gate-relay is treated as a manual
  override: the operator (or any other role) who wrote the ``NEXT: pr-review
  <ref>`` has decided the gate should run now, and admission gets out of the
  way. The naysayer's own L1 CI-gate short-circuit at ``pr_review.py:1613``
  still holds — an INVOKE on non-SUCCESS CI returns COMMENT without a model
  call — so R0-OVERRIDE cannot burn a model round on pending / red CI. The
  design principle in msg-2566 §A-3 R6 note ("operator の手動 `NEXT: pr-review`
  は常に override として通る。自己指名だけが dedup 対象") is generalised here
  from R6-only to all admission states. Without this, an operator summoned by
  R3 or R5 was trapped: their manual re-nomination hit the same escalation
  and re-summoned them (PR-review msg-(gate) BLOCKING-2).
* **R1c** — ``head_conflicting is True`` (GitHub ``mergeable == CONFLICTING``) AND the head is
  NOT in ``implementer_routed_heads``. ``ROUTE_IMPLEMENTER``: merge the base, resolve the
  conflict, push, and hand back with ``NEXT: pr-review``. Judged BEFORE every rollup rule and
  whatever the rollup says (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.2, Obj-1-1): a
  conflicting head cannot be merged as it stands, and its CI — empty because GitHub could not
  build the merge ref, or green / red / pending against an old base — is about a merge that
  will not happen. Waiting on it (R2), routing a CI fix for it (R4), deduping on it (R6), or
  approving it (R1b / R7) all answer the wrong question. The empty-rollup case is how this
  rule was found: a conflicting PR got no pull_request CI run, R1a deferred for 5 min, and R1b
  then read the empty rollup as "no CI configured" (#370).
* **R1d** — ``head_conflicting is True`` AND the head IS in ``implementer_routed_heads``.
  ``ROUTE_HUMAN`` (the R5 treatment): the implementer was already sent back once on this head
  — for a conflict, or for red CI — and did not push. ``implementer_routed_heads`` is ONE set
  for both causes, so the two cross-cause cases (R4, then the same head conflicts → R1d; R1c,
  then the same head goes red → R5) both end at a human, by design (v0.2).
* **R1a** — rollup is empty AND ``now - head_pushed_at <= CAP_EMPTY_RACE``.
  ``DEFER``. The GitHub Actions CheckSuite is not populated instantly on push
  — the checks API can return ``[]`` for several seconds after the ref moves
  even when CI IS configured for this repo. Treating that transient ``[]`` as
  R1's old "no CI configured" would wake the naysayer (pr_review.py:1613
  short-circuits with COMMENT on UNKNOWN CI) on every tick during the race,
  and if the implementer read the COMMENT as a rejection it would push a
  "fix" — a pathological loop the PR-review flagged as BLOCKING-1. R1a
  DEFERs during a bounded startup grace so the CheckSuite has time to
  populate; on the next tick the rollup is non-empty and R2-R7 take over.
  The clock is the **push time**, not the commit time (v0.3.3 fix for
  PR-review msg-(gate) round 2 BLOCKING): a cherry-pick or a fresh push of
  an existing branch has a stale committed_date but a fresh push_age, and
  the CheckSuite race is bound to the push, not the commit.
* **R1b** — rollup is empty AND ``now - head_pushed_at > CAP_EMPTY_RACE``.
  ``INVOKE``. Past the startup grace, an empty rollup is genuinely "no CI
  configured for this PR" (or CI is misconfigured beyond the startup
  window). The gate runs; the naysayer's L1 CI-gate short-circuit is the
  fail-closed default. This is a single COMMENT, not a loop: the implementer
  does not push a "fix" for "CI is UNKNOWN — please configure Actions".
* **R2** — CI incomplete and ``now - ci_clock_start.at <= cap``. ``DEFER``.
  Self-nominate the next ``NEXT: pr-review <ref>`` — do NOT invoke the model
  (INV-CI-1).
* **R3** — CI incomplete and CAP exceeded. ``ROUTE_HUMAN``. Escalation reason
  names the incomplete check and the clock used, so an operator can tell "the
  CI is genuinely stuck" from "we fell back to the commit clock and it fired
  because the commit is old". A summoned operator who wants to force an
  invocation despite the stall re-writes the handoff by hand — that flips
  ``nomination_is_self`` to ``False`` and R0-OVERRIDE fires (PR-review
  msg-(gate) BLOCKING-2).
* **R4** — CI red and this head has NOT been routed to the implementer for a
  CI fix in this thread. ``ROUTE_IMPLEMENTER``. The conductor writes a
  machine-readable ``<!-- mindwire:ci-route v1 ... -->`` marker on the relay
  message so R5 can distinguish "first red on this head" from "second red on
  the same head without a new push".
* **R5** — CI red and this head has already been routed to the implementer.
  ``ROUTE_HUMAN``. Loop-safety: an implementer that could not fix the CI in
  one round should not be dispatched again without a human deciding. Operator
  who wants a retry on the same red head does so by manual handoff (R0-OVERRIDE
  path) or by pushing a new commit (which rotates the head out of
  ``implementer_routed_heads``).
* **R6** — CI green and a prior gate verdict already lives on this head in
  this thread. ``ALREADY_REVIEWED``. Do not re-invoke the model; the earlier
  verdict's ``NEXT:`` line is authoritative. This branch is only reached from
  self-nomination (R0-OVERRIDE has already returned INVOKE on manual
  handoffs), so the ``nomination_is_self`` check that used to guard it is
  redundant and has been removed in v0.3.2 — the semantics are unchanged.
  What the caller does with R6 is not decided here: when this head's verdict was an advisory
  APPROVE sent to the implementer for triage and that implementer handed it back, the conductor
  carries the APPROVE on to MERGE or the merge wait without re-invoking the model
  (T-gate-advisory-approve-pr-review-rejected-by-r6 v0.2; ``tests/test_advisory_promotion.py``).
  This function still reads no verdict.
* **R7** — CI green (default). ``INVOKE``.
* **R1e / R1f** — applied LAST, as a replacement: when the rows above answered ``INVOKE``
  (R1b or R7 — the only rows from which the gate can APPROVE) and ``head_conflicting is None``
  (GitHub ``mergeable == UNKNOWN``, still computing — typically right after the base moved),
  the gate is not fired on a PR whose mergeability nobody knows yet. **R1e** ``DEFER`` while
  ``mergeable_unknown_since`` is ``None`` (the caller then records the start) or no more than
  :data:`CAP_MERGE_UNKNOWN` ago; **R1f** ``ROUTE_HUMAN`` past it. Every other row is left as it
  was: DEFER / ROUTE_* / ALREADY_REVIEWED cannot APPROVE (v0.3). The clock is NOT a GitHub
  timestamp: ``updatedAt`` moves on every PR event, so a busy PR never reached the cap
  (Obj-3-1), and ``committedDate`` predates the UNKNOWN by the whole review, so nearly every PR
  went straight to R1f (Obj-4-1). It is the time the conductor first observed UNKNOWN on this
  (head, base), recorded in a ``mindwire:mergeable-unknown`` marker (v0.5 / v0.5') and passed
  back in. R0-OVERRIDE still precedes everything: a person who writes the ``pr-review``
  hand-off by hand fires the gate whatever ``mergeable`` says.

INV-CI-1 (design §A-1): the naysayer model is invoked at most once per
``(head_sha, ci_conclusion)`` pair *along the self-nomination path*. Manual
overrides (R0-OVERRIDE) are counted separately and always allowed — a
deliberate re-invocation by an operator or role is not "waste" but an
explicit ask, and the naysayer's L1 short-circuit still absorbs the
non-SUCCESS cases without a model call. The pending observation on the
self-nomination path costs zero model calls; R6 dedupes a self-nominated
re-invocation on the same reviewed head.

E-CI-RED (design §B-3): the ``red → implementer`` edge is the CI-fix routing,
NOT carve-out ②. Carve-out ② is the *verdict content* being relayed by the
PR-gate; this module never sees a verdict. The two edges have different
inputs, different decision points, and different owners.

Attribution
-----------

T-operator-board msg-2566 §A (design v0.3), msg-2568 §A/§B (v0.3.1 —
total-function ``ci_clock_start`` and the ``gate_admission`` rename with
signature-level INV-CI-2 enforcement), PR-review msg-(gate) BLOCKING-1/-2
(v0.3.2 — empty-rollup race split into R1a/R1b, R0-OVERRIDE promoted from
R6-only to top-level), PR-review msg-(gate) round-2 BLOCKING (v0.3.3 —
R1a/R1b discriminator switched from ``head_committed_date`` to
``head_pushed_at`` so cherry-picks / branch reuses / any push of an
existing commit stop mis-firing R1b during the CheckSuite startup race).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class GateAdmission(StrEnum):
    """The admission verdict for a ``NEXT: pr-review <ref>`` handoff.

    See the module docstring for what each value means; the ``rule`` field on
    :class:`AdmissionResult` names the row of §A-3 that produced the verdict.
    """

    INVOKE = "invoke"
    DEFER = "defer"
    ROUTE_IMPLEMENTER = "route_implementer"
    ROUTE_HUMAN = "route_human"
    ALREADY_REVIEWED = "already_reviewed"


class Clock(StrEnum):
    """Which reference clock :func:`ci_clock_start` used.

    ``CHECK`` — at least one check in the rollup carried a ``started_at`` or
    ``created_at`` and we took the minimum. This is the normal path and pairs
    with :data:`CAP_CHECK`.

    ``COMMIT`` — no check contributed a timestamp (a rare rollup shape where
    every entry is still queued with null timestamps *and* has no
    ``created_at`` either — most often when the rollup itself is empty and the
    caller still wants a clock). We fell back to the head commit's
    ``committed_date``. That clock is guaranteed to be earlier than the true
    CI start (a commit exists before its checks queue), so it can only
    escalate *early*, never late. The escalation reason names ``clock=commit``
    so an operator can tell "genuinely stuck" from "old commit pushed today".
    Pairs with :data:`CAP_NOCLOCK`.
    """

    CHECK = "check"
    COMMIT = "commit"


@dataclass(frozen=True)
class CheckRow:
    """One row of the PR head's status rollup, normalised for admission input.

    Callers (a future ``fetch_check_rollup`` method on ``GitHubClient``, or the
    operator tick's ``observe.py``) are responsible for mapping GraphQL's
    ``CheckRun`` and ``StatusContext`` variants onto this shape. The fields
    admission actually needs are minimal and stable across both:

    * ``name`` — the check's display name (used only in the R3 escalation
      string; not a routing key).
    * ``status`` — the completion state. Compared *equal* to :data:`COMPLETED`
      and nothing else, so any value other than ``"completed"`` means
      "not concluded".
    * ``conclusion`` — the coloured outcome, or ``None`` when not concluded.
      Compared against :data:`RED_CONCLUSIONS`.
    * ``started_at`` / ``created_at`` — either may be ``None`` (queued checks
      have no ``started_at``; ``StatusContext`` has no ``started_at`` field
      at all). The clock takes the first non-null in that order; when both
      are null the row simply contributes nothing to the clock.

    Deliberately not present: ``head_sha`` (single-valued at the rollup
    level), ``url`` (not a routing input), or the raw GraphQL node. This keeps
    the row a trivially-constructible test fixture and prevents the admission
    function from growing back-channel dependencies on the caller's client.
    """

    name: str
    status: str
    conclusion: str | None
    started_at: datetime | None
    created_at: datetime | None


@dataclass(frozen=True)
class ClockStart:
    """The reference timestamp for the CI wait budget, and which clock it came from."""

    at: datetime
    source: Clock


@dataclass(frozen=True)
class AdmissionResult:
    """The admission verdict + audit trail for one ``gate_admission`` call.

    * ``admission`` — the routing decision (:class:`GateAdmission`).
    * ``rule`` — the design §A-3 row that fired (``"R1"`` … ``"R7"``); useful
      for metrics and for the ``board_events.reason`` column when this lands
      in the operator board.
    * ``reason`` — a one-line human-readable justification. For R3/R5 this is
      the escalation message the caller passes to the human; for R2 it names
      the clock and start time so a debug log can reconstruct the wait budget.
    """

    admission: GateAdmission
    rule: str
    reason: str


#: The GitHub CheckRun status value that means "concluded" — every other
#: value (``"queued"``, ``"in_progress"``, ``None``, or any StatusContext
#: pre-completion state normalised by the caller) counts as incomplete.
COMPLETED: str = "completed"

#: The conclusion values that make a completed rollup ``red`` (design §A-1
#: 完了判定と時計を分離する). ``neutral`` and ``skipped`` are green per
#: existing gate policy (:data:`~spirrow_mindwire.github.client._CI_OK_CONCLUSIONS`);
#: ``success`` is the primary green.
RED_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)

#: CAP for the ``CHECK`` clock (§A-2). Sized against the observed maximum in
#: T-operator-board PR #222 (2.5 h between push and CI success on msg-2562);
#: 6 h leaves headroom for a self-hosted runner queue while still firing
#: within one working day.
CAP_CHECK: timedelta = timedelta(hours=6)

#: CAP for the ``COMMIT`` clock (§A-2). Doubled because the ``committed_date``
#: fallback is guaranteed to be earlier than the true CI start — a
#: ``CAP_CHECK``-sized budget on that clock would systematically escalate
#: early when a several-hours-old commit is pushed. 12 h is the smallest cap
#: that keeps the "old commit pushed today" case out of the human's queue
#: without opening a genuinely-stuck CI beyond one working day. The
#: R3-escalation reason always names ``clock=commit`` in this branch so the
#: operator can distinguish a real stall from a fallback-clock false-early.
CAP_NOCLOCK: timedelta = timedelta(hours=12)

#: Startup grace for the "empty rollup" case (v0.3.2, PR-review msg-(gate)
#: BLOCKING-1; discriminator switched from committed_date to push time in
#: v0.3.3, PR-review msg-(gate) round-2 BLOCKING). GitHub Actions CheckSuites
#: do not populate instantly on push — the checks API can return ``[]`` for
#: several seconds (occasionally longer) even when CI IS configured. During
#: this window R1a DEFERs so the naysayer is not woken up to fail-close on
#: an UNKNOWN rollup only to loop on the implementer's "fix". Sized
#: generously (5 min ≫ typical Actions population time of seconds) so a slow
#: scheduler run never mis-classifies a race as "no CI configured". Past
#: this cap, R1b returns INVOKE on the assumption CI is genuinely absent —
#: the naysayer's L1 CI-gate short-circuit at ``pr_review.py:1613`` then
#: handles it deterministically with a single COMMENT (no loop, no model
#: call). Measured against ``head_pushed_at``, not the commit clock, so a
#: cherry-pick or a re-pushed existing branch stays in the grace window.
CAP_EMPTY_RACE: timedelta = timedelta(minutes=5)

#: How long R1e may DEFER a would-be INVOKE while GitHub answers ``mergeable == UNKNOWN``
#: (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.3). Measured from ``mergeable_unknown_since``
#: — the conductor's own record of the first UNKNOWN on this (head, base) — never from a GitHub
#: clock (see the R1e / R1f entry in the module docstring). GitHub normally settles
#: ``mergeable`` within seconds of being asked, and the caller re-reads twice within the tick
#: before deferring at all, so 15 min of UNKNOWN means GitHub is not settling it: a human looks.
CAP_MERGE_UNKNOWN: timedelta = timedelta(minutes=15)


def _concluded(rollup: Sequence[CheckRow]) -> bool:
    """Rollup is non-empty and every check's ``status`` equals :data:`COMPLETED`.

    Reads no timestamp — a queued check with ``started_at=None`` cannot crash
    this function (design §A-1: 完了判定は timestamp を一切読まない).
    """
    if not rollup:
        return False
    return all(c.status == COMPLETED for c in rollup)


def _red(rollup: Sequence[CheckRow]) -> bool:
    """Rollup is concluded and at least one conclusion is in :data:`RED_CONCLUSIONS`.

    ``conclusion or ""`` normalises ``None`` to a value that cannot match any
    element of the red set; a completed check without a conclusion (a race
    on a re-run) is therefore treated as not-red, matching the
    naysayer's fail-closed handling of the same rollup shape.
    """
    return _concluded(rollup) and any((c.conclusion or "") in RED_CONCLUSIONS for c in rollup)


def rollup_is_red(rollup: Sequence[CheckRow]) -> bool:
    """Public form of the red test R4 / R5 apply (``_red``), for the conductor's gate resume.

    The resume check (``conductor.gate_resume``) must call a rollup red exactly when admission
    would, or a head admission routed to the implementer could fail its own resume check.
    """
    return _red(rollup)


def ci_clock_start(
    rollup: Sequence[CheckRow],
    head_committed_date: datetime,
) -> ClockStart:
    """Return the reference timestamp for CI's wait budget.

    Total function (design §A-4 property test #1): every combination of null
    timestamps in ``rollup`` — including an empty rollup — returns a valid
    :class:`ClockStart` without raising. The rule:

    1. For each check, use ``started_at`` if non-null, else ``created_at``.
       A check whose both fields are null contributes nothing.
    2. If at least one check contributed a timestamp, return ``min(...)``
       with :attr:`Clock.CHECK` (paired with :data:`CAP_CHECK`).
    3. Otherwise, fall back to ``head_committed_date`` with
       :attr:`Clock.COMMIT` (paired with :data:`CAP_NOCLOCK`).

    ``min`` of the observed set is chosen (not ``max``) so that as required
    checks appear later in the tick — matrix expansion, delayed scheduling,
    a required-workflow set change mid-flight — the clock only moves
    *earlier*. That means the CAP can fire early on a legitimately slow
    rollup, never late on one that was silently stalled: the direction of the
    error is fixed toward the human's queue rather than toward silent
    infinite waiting.
    """
    observed: list[datetime] = []
    for check in rollup:
        ts = check.started_at if check.started_at is not None else check.created_at
        if ts is not None:
            observed.append(ts)
    if observed:
        return ClockStart(at=min(observed), source=Clock.CHECK)
    return ClockStart(at=head_committed_date, source=Clock.COMMIT)


def _r3_escalation(
    rollup: Sequence[CheckRow],
    clock: ClockStart,
    head_sha: str,
) -> str:
    """Build the R3 human-terminal reason string.

    Names (a) which checks are still incomplete and their status, (b) which
    clock decided the CAP, and (c) the start timestamp. The clock name lets
    an operator distinguish a genuinely-stuck CI from a false-early
    escalation on the ``committed_date`` fallback (§A-2).
    """
    incomplete = [f"{c.name}({c.status})" for c in rollup if c.status != COMPLETED]
    checks_part = ", ".join(incomplete) if incomplete else "<no incomplete checks>"
    return (
        f"CI stuck on {head_sha[:12]}: {checks_part}; "
        f"clock={clock.source.value}, started {clock.at.isoformat()}"
    )


def gate_admission(
    *,
    rollup: Sequence[CheckRow],
    head_sha: str,
    head_committed_date: datetime,
    head_pushed_at: datetime,
    now: datetime,
    nomination_is_self: bool,
    verdict_heads: frozenset[str],
    implementer_routed_heads: frozenset[str],
    head_conflicting: bool | None,
    mergeable_unknown_since: datetime | None,
) -> AdmissionResult:
    """Answer whether the PR gate may be invoked now, and if not who is next.

    See the module docstring for the admission table (R0 / R1a-R1f / R2-R7).
    This function is pure — no I/O, no clock reads (``now`` is passed in), no
    mutable state. Every observation the caller must lift from the world is a
    parameter, so a fake CI rollup + a fixed ``now`` deterministically drives
    the entire decision surface.

    ``verdict`` is deliberately absent from the signature (INV-CI-2 改,
    design §B-2). Reading the PR-gate verdict *content* is therefore
    structurally impossible in this function — carve-out ② lives with the
    PR-gate driver, not here. A signature test in
    :mod:`tests.test_gate_admission` pins that absence.

    Parameters
    ----------
    rollup :
        The head SHA's status rollup, one :class:`CheckRow` per check. Empty
        can mean two things and this function distinguishes them by the commit
        clock: "CI has not yet populated the CheckSuite after this push" (R1a,
        DEFER) or "this PR genuinely has no CI configured" (R1b, INVOKE). The
        caller must not conflate "empty" with "not yet fetched" — a failed
        fetch should be raised at the caller, not passed in as empty.
    head_sha :
        The PR's current head SHA. Used to key ``verdict_heads`` and
        ``implementer_routed_heads`` and to identify the PR in the escalation
        message (R3/R5).
    head_committed_date :
        The commit's ``committedDate`` (the ``authored_date`` is not right —
        an old commit can be committed today). Used by :func:`ci_clock_start`
        as the last-resort clock (R2/R3 with all-null rollup) per msg-2568
        §A-2. NOT used for the R1a/R1b discriminator — that was the
        PR-review msg-(gate) round-2 BLOCKING flaw fixed in v0.3.3 by adding
        :param:`head_pushed_at`.
    head_pushed_at :
        The commit's *push* time to the remote — when this SHA first appeared
        at ``head`` on the PR. Fixes the PR-review msg-(gate) round-2
        BLOCKING objection: ``head_committed_date`` was factually wrong as
        an R1a/R1b discriminator because a cherry-pick or a fresh push of an
        existing branch has a commit_age past ``CAP_EMPTY_RACE`` even though
        the push (and therefore the CheckSuite startup race) happened seconds
        ago. Callers should provide the best-available proxy in preference
        order: GraphQL ``PullRequest.commits.nodes[-1].commit.pushedDate`` for
        the head, then REST ``pull_request.head.repo.pushed_at``, then REST
        ``pull_request.updated_at`` — all always non-null on any PR that a
        ``NEXT: pr-review`` handoff could be routing to. This is a strictly
        better clock than committed_date for BOTH the R1a/R1b discriminator
        AND (in a future refactor) the ci_clock_start fallback, but v0.3.3
        touches only the discriminator to keep the msg-2568 decision on
        ci_clock_start intact.
    now :
        The current wall clock. Passed as a parameter so tests can drive
        the CAP boundary deterministically.
    nomination_is_self :
        ``True`` if the latest ``NEXT: pr-review <ref>`` was authored by the
        conductor's own pr-gate-relay (a DEFER wake-up). ``False`` if the
        operator or a role wrote the handoff by hand — v0.3.2 promotes this
        to a top-level R0-OVERRIDE so a manual handoff always INVOKEs,
        regardless of admission state. This was extended from the msg-2566
        R6-only override (which trapped operators summoned by R3 / R5 in
        re-escalation loops, PR-review msg-(gate) BLOCKING-2) to cover every
        state. The naysayer's L1 CI-gate short-circuit at ``pr_review.py:1613``
        still absorbs non-SUCCESS CI without a model call.
    verdict_heads :
        The set of head SHAs on which a PR-gate verdict already exists in
        this thread. Derived by the caller from the thread's ``pr-gate-relay``
        author messages (a marker or heading naming the head is enough).
    implementer_routed_heads :
        The set of head SHAs the implementer has already been sent back on,
        for either cause: a CI-red fix (R4) or a base conflict (R1c). Derived
        from the ``<!-- mindwire:ci-route v1 ... -->`` markers the conductor
        writes on both rules (design §A-5; the marker's ``cause`` tells a
        reader which, and is not read here). Renamed from
        ``ci_red_routed_heads`` when R1c started writing the same marker
        (v0.2, Obj-1-2): the old name would now misdescribe the set. R5 / R1d
        fire the second time the same head needs the implementer *without*
        an intervening push.
    head_conflicting :
        GitHub's ``PullRequest.mergeable`` for the head: ``True`` for
        ``CONFLICTING`` (R1c / R1d), ``False`` for ``MERGEABLE``, ``None`` for
        ``UNKNOWN`` (still computing — R1e / R1f may replace an INVOKE). No
        default, deliberately: a caller that forgot to pass it would
        otherwise silently re-open the misread this parameter exists to close.
    mergeable_unknown_since :
        When the conductor first observed ``mergeable == UNKNOWN`` on this
        (head, base), read back from its ``mindwire:mergeable-unknown``
        marker, or ``None`` when there is no such record yet. Read only by
        R1e / R1f; ``None`` there means "start the clock now" (R1e, and the
        caller writes the marker). The reader drops a marker whose time lies
        in the future, so a caller never passes a value later than ``now``.

    Returns
    -------
    :class:`AdmissionResult`
        The verdict, the design §A-3 rule that fired, and a one-line reason.
    """
    # R0-OVERRIDE: any handoff not authored by the conductor's own self-wake
    # is a manual override — invoke the gate. The naysayer's L1 CI-gate at
    # pr_review.py:1613 short-circuits non-SUCCESS CI with a COMMENT (no model
    # call), so an operator who forces the gate on stuck / red CI still gets
    # a deterministic response without burning a review round. This fixes the
    # PR-review msg-(gate) BLOCKING-2 trap: a summoned operator (R3 / R5) can
    # now break out of the escalation loop by re-writing the handoff by hand.
    if not nomination_is_self:
        return AdmissionResult(
            admission=GateAdmission.INVOKE,
            rule="R0-OVERRIDE",
            reason=(
                f"manual override on {head_sha[:12]}: nomination is not self-authored, "
                f"admission bypassed"
            ),
        )

    # R1c / R1d: the head conflicts with its base. Whatever the rollup says — empty (no merge
    # ref, so no pull_request CI: the #370 misread), pending, red or green — it is about a merge
    # that cannot happen, so it is judged before every rollup rule (v0.2, Obj-1-1).
    if head_conflicting is True:
        if head_sha in implementer_routed_heads:
            return AdmissionResult(
                admission=GateAdmission.ROUTE_HUMAN,
                rule="R1d",
                reason=(
                    f"{head_sha[:12]} conflicts with its base, and the implementer was already "
                    f"sent back on this head with no new push — implementer loop-safety "
                    f"escalation"
                ),
            )
        return AdmissionResult(
            admission=GateAdmission.ROUTE_IMPLEMENTER,
            rule="R1c",
            reason=(
                f"{head_sha[:12]} conflicts with its base (mergeable=CONFLICTING): routing to "
                f"implementer to merge the base and resolve"
            ),
        )

    table = _rollup_table(
        rollup=rollup,
        head_sha=head_sha,
        head_committed_date=head_committed_date,
        head_pushed_at=head_pushed_at,
        now=now,
        verdict_heads=verdict_heads,
        implementer_routed_heads=implementer_routed_heads,
    )
    # R1e / R1f replace only an INVOKE (R1b / R7) — the one exit from which the gate can APPROVE
    # — and only while GitHub has not said whether the head merges (v0.3).
    if table.admission is not GateAdmission.INVOKE or head_conflicting is not None:
        return table
    if mergeable_unknown_since is None or now - mergeable_unknown_since <= CAP_MERGE_UNKNOWN:
        since = "now" if mergeable_unknown_since is None else mergeable_unknown_since.isoformat()
        return AdmissionResult(
            admission=GateAdmission.DEFER,
            rule="R1e",
            reason=(
                f"mergeable UNKNOWN on {head_sha[:12]} (would have been {table.rule}); "
                f"unknown since {since}, cap={CAP_MERGE_UNKNOWN}: waiting for GitHub to settle it"
            ),
        )
    return AdmissionResult(
        admission=GateAdmission.ROUTE_HUMAN,
        rule="R1f",
        reason=(
            f"GitHub has not settled mergeable on {head_sha[:12]}: UNKNOWN since "
            f"{mergeable_unknown_since.isoformat()}, past cap={CAP_MERGE_UNKNOWN} "
            f"(would have been {table.rule})"
        ),
    )


def _rollup_table(
    *,
    rollup: Sequence[CheckRow],
    head_sha: str,
    head_committed_date: datetime,
    head_pushed_at: datetime,
    now: datetime,
    verdict_heads: frozenset[str],
    implementer_routed_heads: frozenset[str],
) -> AdmissionResult:
    """R1a / R1b / R2-R7: the rollup half of the table, which the mergeable rules leave as is."""
    # R1a / R1b: empty rollup. Distinguish "CheckSuite has not populated yet"
    # (a transient race on GitHub Actions startup latency, PR-review msg-(gate)
    # BLOCKING-1) from "this PR genuinely has no CI configured" by the age of
    # the *push*, NOT the commit. The v0.3.2 fix reused ``head_committed_date``
    # here; the PR-review msg-(gate) round-2 objection was that this was
    # factually wrong: a cherry-pick or a fresh push of an existing branch
    # has ``commit_age > CAP_EMPTY_RACE`` even though the push happened
    # seconds ago and the CheckSuite is in its startup race. v0.3.3 switches
    # the discriminator to ``head_pushed_at`` — a strictly better proxy for
    # "when could the CheckSuite have started to populate". Fresh push +
    # empty rollup → DEFER; wait a tick and let the CheckSuite show up. Old
    # push + empty rollup → INVOKE; the naysayer's L1 CI-gate handles the
    # "no CI" case deterministically with a single COMMENT (no loop).
    if not rollup:
        push_age = now - head_pushed_at
        if push_age <= CAP_EMPTY_RACE:
            return AdmissionResult(
                admission=GateAdmission.DEFER,
                rule="R1a",
                reason=(
                    f"empty rollup for {head_sha[:12]} within CheckSuite startup grace "
                    f"(push_age={push_age}, cap={CAP_EMPTY_RACE}): "
                    f"waiting for CheckSuite to populate"
                ),
            )
        return AdmissionResult(
            admission=GateAdmission.INVOKE,
            rule="R1b",
            reason=(
                f"empty rollup for {head_sha[:12]} past CheckSuite startup grace "
                f"(push_age={push_age}, cap={CAP_EMPTY_RACE}): "
                f"assuming no CI configured"
            ),
        )

    concluded = _concluded(rollup)

    # R2 / R3: CI not concluded. The clock never crashes even when every
    # check has null timestamps — ci_clock_start falls back to the commit
    # clock and CAP_NOCLOCK takes over (design §A-2 total-function property).
    if not concluded:
        clock = ci_clock_start(rollup, head_committed_date)
        cap = CAP_CHECK if clock.source is Clock.CHECK else CAP_NOCLOCK
        if now - clock.at <= cap:
            return AdmissionResult(
                admission=GateAdmission.DEFER,
                rule="R2",
                reason=(
                    f"CI incomplete on {head_sha[:12]}; "
                    f"clock={clock.source.value}, started {clock.at.isoformat()}"
                ),
            )
        return AdmissionResult(
            admission=GateAdmission.ROUTE_HUMAN,
            rule="R3",
            reason=_r3_escalation(rollup, clock, head_sha),
        )

    # From here concluded is True. Timestamps are not consulted; the wait
    # clock is meaningless once every check has a conclusion.
    if _red(rollup):
        # R5 wins over R4 for a repeat red on the same head — an implementer
        # who could not fix the CI in one round should not be dispatched a
        # second time without a human deciding. An operator who wants to
        # retry the implementer despite the loop-safety escalation does so
        # via a manual handoff (R0-OVERRIDE path above) or by pushing a new
        # commit (which rotates the head out of implementer_routed_heads).
        if head_sha in implementer_routed_heads:
            return AdmissionResult(
                admission=GateAdmission.ROUTE_HUMAN,
                rule="R5",
                reason=(
                    f"CI red twice on {head_sha[:12]} with no new push — "
                    f"implementer loop-safety escalation"
                ),
            )
        # R4: first red on this head. Caller stamps the ci-route marker on
        # the relay message so the next tick's R5 branch can see it.
        return AdmissionResult(
            admission=GateAdmission.ROUTE_IMPLEMENTER,
            rule="R4",
            reason=f"CI red on {head_sha[:12]}: routing to implementer for a fix",
        )

    # concluded ∧ ¬red past this point.
    # R6: same head + prior verdict on self-nomination. Do NOT re-invoke; the
    # earlier verdict's NEXT: line is authoritative. The old ``and
    # nomination_is_self`` guard is dropped in v0.3.2 because R0-OVERRIDE has
    # already returned on any non-self handoff — R6 is only reachable from a
    # self-nomination wake-up, so the check would be redundant. Semantics
    # unchanged; a manual re-review on a previously-reviewed head still
    # short-circuits at R0-OVERRIDE, not here.
    if head_sha in verdict_heads:
        return AdmissionResult(
            admission=GateAdmission.ALREADY_REVIEWED,
            rule="R6",
            reason=(f"gate already produced a verdict on {head_sha[:12]}; self-nomination dedup"),
        )
    # R7: CI green (default). Fresh gate.
    return AdmissionResult(
        admission=GateAdmission.INVOKE,
        rule="R7",
        reason=f"CI green on {head_sha[:12]}: fresh gate",
    )
