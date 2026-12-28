"""Head-skip nomination predicate — the sweep's per-thread launch decision (2026-08-11).

The scheduled sweep (``deploy/run-conductor-scheduled.ps1``) walks its candidate list every tick
and, for each candidate, needs to decide: **launch the conductor, defer, or skip?** The previous
predicate (``Test-CanSkip`` in the wrapper) answered by comparing ``(head_msg_id, control_state)``
equality — SAME head AND SAME control → SKIP. That kept the sweep cheap on idle threads but had a
silent failure mode measured on 2026-08-11: a thread whose head *did* move but whose nomination
target and control state were unchanged (an in-thread self-nomination such as "NEXT: Bohr — but
not yet") produced a fresh head every turn, defeated the equality check, and got launched every
tick — burning inferences on 12 launches/hour with nothing to show for it. Worse, because the sweep
processes at most one candidate per tick (``thread did work — sweep done``), the spinning candidate
occupied the sweep's whole throughput and *starved* the other 13 candidates behind it.

**This module replaces that predicate.** Instead of head-msg-id equality, the predicate:

1. **Parses the last ``NEXT: <token>`` line of the head message body** (module :mod:`.handoff`
   already does this — we reuse ``parse_next_token`` for the parse and only add token normalisation
   here per ADR-2026-05-29-11 lowercase + separator-normalisation). The parser does NOT look up the
   token against a persona roster — an unknown persona name is NOT allowed to fall into "not a
   loop participant, skip"; it fails **open** into a launch (fail-open = fail-safe here).

2. **Runs a two-stage judgment** (:func:`decide`), preceded by a status gate:

   - **Stage 0 (thread status, T-sweep-admission-ignores-thread-status).** A thread whose
     magickit status is finished (:func:`spirrow_mindwire.chatroom.status.is_terminal_status`)
     → :attr:`Decision.SKIP` with reason ``thread-<status>``. Without it a finished thread left
     in ``sweep.json`` was LAUNCHed, the role spent a full inference, and magickit refused the
     post only afterwards (``ChatroomThreadResolvedError``). Stage 0 fails **open**: an empty
     status (fetch failed, field missing) or an unrecognised one decides nothing and falls
     through to Stage 1.
   - **Stage 1 (stop tokens).** ``token in {none, human}`` → :attr:`Decision.SKIP` with reason
     ``stop-token``. Stage 1 reads *nothing else* — no timing state, no record, no clock. This is
     what fixes the failure this module was written for: the stop-token skip set is fixed at
     ``{none, human}`` and cannot shrink or expand no matter what happens in Stage 2, so the head-
     skip cache can never silently swallow a live thread.
   - **Stage 2 (time judgment).** For everything else — including ``UNRESOLVED`` (unparseable /
     missing / weird ``NEXT:``) — the output is either :attr:`Decision.LAUNCH` or
     :attr:`Decision.DEFER`, never SKIP. ``UNRESOLVED`` fails **open** into LAUNCH (which is why
     Stage 2 is not written as an ``if token == unresolved: launch`` branch — the fail-open is a
     structural consequence of "Stage 2 never returns SKIP" plus "Stage 1 stops only ``{none,
     human}``", not a special case a future refactor might drop).

3. **Backoff for the degenerate path** (head moves but nomination and control do not — the
   spec-degeneracy case above). When ``progressed == False``, ``launch_attempts`` accumulates and
   the required delay grows :math:`\\text{BASE} \\cdot 2^{n-1}` capped at :attr:`CAP`. The delay
   **never** terminates in a SKIP — the sweep DEFERs while below the delay and LAUNCHes when the
   delay elapses. This is the design's core invariant: **backoff is a floor on launch rate, not a
   permanent silence.**

4. **Progress unwinds the backoff.** ``progressed`` is ``True`` when ANY of three moves is
   detected: (a) the nomination differs from the last LAUNCH baseline
   (``nomination_at_launch``), (b) the control state differs from the last LAUNCH baseline, or
   (c) BOTH the current token AND ``last_observed_nomination`` are populated AND they differ.
   Disjunct (c) is what makes a **park→resume** a progress event: a thread parked with
   ``NEXT: human`` (SKIP) and then resumed to the pre-park nomination has the SAME launch
   baseline, but the intermediate ``human`` observation is visible in
   ``last_observed_nomination``, so backoff is correctly reset. The both-populated guard on
   disjunct (c) prevents a persistent-network-outage loop where the fail-open synthetic
   ``token=""`` would otherwise trip the disjunct against the preserved observation on every
   failed-fetch tick, resetting the backoff and launching on every tick forever (Tier B
   naysayer round 4). Head-msg-id changes ALONE do NOT count as progress: two different
   msg-ids that both say ``NEXT: Bohr`` under the same control state are, for scheduling
   purposes, the same input. The head msg-id is still recorded (``head_msg_id_at_launch``)
   for **audit only**; it is never consulted by :func:`decide`.

5. **Head cache TTL** (:attr:`HEAD_CACHE_TTL`). Head-msg-id equality does not catch an *edit* to
   the existing head message (the msg id is unchanged, only its body is). To bound how long a
   stealth edit stays invisible, every record carries ``head_observed_at`` and the caller
   re-parses when it has aged out. The caller is expected to look at
   :attr:`Record.head_observed_at` before deciding to reuse a cached head body; :func:`decide`
   itself does not fetch anything.

Cost invariants worth stating outright, because the spec depends on them:

- **The stop-token skip set is fixed and closed** at ``{none, human}``. This is the "the head-skip
  cache can never starve a live thread" property. Property-tested at test #2.
- **Backoff has an upper bound** (:attr:`CAP`) and never terminates. Even a degenerate spin
  eventually launches every :attr:`CAP` (defaults: 1 launch/hour). The *progress* path (a thread
  whose nomination changes every turn) has no upper bound by design: that is the human-approved
  invariant "a progressing thread never backs off", and nothing in this module caps it. Starving
  the other candidates — the harm described at the top of this docstring — is prevented by the
  sweep's launch fairness in ``deploy/lib/SweepFairness.ps1``, which owns that rule; it is not
  restated here. When a thread is the only LAUNCH candidate, how often it launches is set only by
  the tick interval and by session wall-clock time, with Windows scheduler's
  ``MultipleInstancesPolicy=IgnoreNew`` keeping the conductor to one live process; that is
  deliberate, so a progressing thread is never held back. The most progress-path launches any
  one thread received inside 60 minutes was 6, measured 2026-09-17 to 2026-09-30 (method under
  ``BASE`` below; session median 3.2 min, p90 23.4 min, n=425). That is an observation, not a
  limit.
- **``eligible_at`` is a display value only**. It is emitted on every verdict (for report-mode
  audit and for the log) but never persisted to the record — the record only stores observations
  (``last_launch_at`` etc.), and :func:`decide` recomputes the eligibility each call. Storing a
  derived schedule value in the record would double-book the source of truth and drift the moment
  ``BASE`` / ``CAP`` change (Einstein Objection 2, Bohr msg-878).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from spirrow_mindwire.chatroom.status import is_terminal_status

from .handoff import (
    HUMAN_TOKEN,
    NONE_TOKEN,
    OPERATOR_TOKEN,
    HumanAsk,
    TerminalView,
    human_task_refused,
    none_refused_after_cutoff,
    operator_refused_after_cutoff,
    parse_next_token,
    resolve_handoff,
    terminal_form_view,
)

# --- Constants (policy calls, not derived values) ------------------------------------------------
#
# NONE of these three are derived. They are collected here so a future observation-driven tune
# (e.g. "sessions started running to 30 min, so BASE should move up") can find them without
# grep-hunting the file. Change ONLY when a concrete observation says the current value is wrong,
# and record the observation in the git commit message.
#
# BASE
#   Rationale: BASE is the first no-progress backoff step, measured from ``last_launch_at``. It is
#   NOT what keeps a conductor launch from overlapping its own next tick: the scheduler's
#   ``MultipleInstancesPolicy=IgnoreNew`` does that on its own (see docs/deploy.md's task table),
#   because a tick that fires while a session is still running is dropped. So BASE is not
#   required to be >= session length + 1 tick, and 15 min does not meet that bound: sessions are
#   ``PT4H`` (14400 s) worst case (kill).
#
#   What BASE does in practice: it is the floor on how soon a thread that made no progress is
#   launched again. A session that itself ran 15 min or longer has used BASE up by the time it
#   ends, so BASE only delays the relaunch after a shorter session, and that is nearly all of
#   them.
#
#   Measured 2026-09-17 to 2026-09-30 from the wrapper's ``conductor-YYYY-MM-DD.log`` files on
#   the conductor host: all projects, wall clock from a candidate's ``head_skip LAUNCH`` line to its
#   ``-> exit=`` line (groups overlap).
#     - Sessions followed by a no-progress relaunch, the ones BASE acts on (n=796): median under
#       1 min, p90 6.0 min, 96% shorter than 15 min.
#     - Sessions that posted at least one round (n=505): p25 2.2 min, median 5.7 min, p75 13.4
#       min, p90 25.1 min, max 64.9 min; 80% shorter than 15 min.
#   15 min is near the 80th percentile of a session that did work, so it is not a session-length
#   floor. It stands as a policy call on the no-progress relaunch rate, not as a value derived
#   from session length.
#
# CAP
#   The steady-state ceiling for the degenerate path. At 60 min a "spin" thread produces 1
#   launch/hour: enough that a human eventually sees it in the log, few enough that it does not
#   crowd the sweep out.
#
# HEAD_CACHE_TTL
#   How long a cached head body may be reused before a re-parse is required. Bounds the delay
#   between an edit to an existing head message (msg-id unchanged) and its being picked up. 60 min
#   matches the CAP so the two policy horizons align — a spin thread's next launch and the TTL
#   re-parse cycle are on the same scale.
BASE: timedelta = timedelta(minutes=15)
CAP: timedelta = timedelta(minutes=60)
HEAD_CACHE_TTL: timedelta = timedelta(minutes=60)


# Stop tokens that terminate the head-skip in Stage 1 with SKIP. This is a **closed** set: adding
# to it silently expands the skip surface (the exact failure this module was written to prevent),
# and removing from it silently shrinks the launch-open surface (a stop signal would become a spin
# instead of a quiet park). Any change here needs a test change and an ADR reference.
#
# ``operator`` joined with T-next-role-name-stands-down-to-human D5 (Bohr msg-5416, design approved
# by Einstein msg-5429): a ``NEXT: operator`` parks exactly like ``NEXT: human``. No ADR covers
# it; the decision reference is that thread. It is the one member that is CONDITIONAL: Stage 1
# SKIPs it only when the head is a well-formed operator request (:func:`_is_parked_operator`). A
# malformed one must launch, because the conductor is what posts the stand-down notice that moves
# the head — skipping it here would park it silently, which is the failure this set guards.
STOP_TOKENS: frozenset[str] = frozenset({NONE_TOKEN, HUMAN_TOKEN, OPERATOR_TOKEN})

# The members of :data:`STOP_TOKENS` whose Stage 1 verdict needs the whole head body, not just its
# token. The head cache (:func:`can_reuse_cached_parse`) keeps only the token, so it must never
# serve one of these (T-operator-task-lane D0). A new conditional member belongs here too.
BODY_DEPENDENT_STOP_TOKENS: frozenset[str] = frozenset({OPERATOR_TOKEN})


#: The ``posted_at`` a head-cache replay is read with. The cached token was computed by
#: :func:`parse_head_token` with the head's real posting time, so the boundary-5 cutoff has
#: already been applied to it: a refused legacy ``NEXT: none`` is cached as ``""``, and a cached
#: ``none`` is a head the cutoff let through (a pre-cutoff legacy settle, or an accepted terminal
#: form, which the cache also replays as ``none``). Replaying the synthetic ``NEXT: <token>`` body
#: with the earliest instant keeps the cutoff from being applied a second time to a body that has
#: no posting time of its own. Within one deploy the cutoff is a constant, and it is set at least
#: 24 h ahead of its commit (msg-8455 §3), so no cached token predates the rule it was read under.
CACHED_TOKEN_POSTED_AT: datetime = datetime.min.replace(tzinfo=UTC)


def _is_parked_operator(head_body: str, *, posted_at: datetime | None) -> bool:
    """Is this ``NEXT: operator`` head the accepted 3-line form? Asks the grammar owner.

    ``posted_at`` is passed because the operator cutoff (``handoff.OPERATOR_MALFORMED_AFTER``)
    reads it: without it a head posted BEFORE the cutoff would be read at an unknown time, i.e. as
    retired, and launched. :func:`parse_head_token` has already read a retired head as ``""``, so
    this is only asked for one the cutoff let through.
    """
    resolved = resolve_handoff(head_body, {}, posted_at=posted_at)
    return resolved.human_ask is HumanAsk.OPERATOR_WORK


def stage1_skips(head_body: str, *, posted_at: datetime | None = None) -> bool:
    """Does Stage 1 of :func:`decide` SKIP this head body? The single owner of that boundary.

    T-role-body-field-divergence-relaunch D1 (Bohr msg-5855/5859, approved by Einstein msg-5858):
    the conductor needs the same answer to decide whether a stop it made from the structured
    ``next_participant`` field is invisible to the sweep (the sweep reads only the body). Both
    callers ask this one function, so the boundary cannot drift between them. It reads nothing but
    the body — no record, no clock, no status — exactly like Stage 1 itself. ``posted_at`` is the
    head's posting time, for the boundary-5 cutoff (:func:`parse_head_token`).
    """
    token = parse_head_token(head_body, posted_at=posted_at)
    return token in STOP_TOKENS and (
        token != OPERATOR_TOKEN or _is_parked_operator(head_body, posted_at=posted_at)
    )


# Conductor stop reasons that TERMINATE a thread until its head moves (design §6.2).
#
# These are not stop *tokens* — the head still says ``NEXT: Bohr``, which is exactly the problem.
# A ``no_progress_to_human`` stop means the nominated participant was started and posted nothing,
# and re-running the same head produces the same nothing: Stage 2 rightly sees no progress, backs
# off, and retries forever at CAP (measured: 72 DEFER(3600s) retries on one thread). Backoff is a
# floor on the launch RATE and by design never terminates, so the fix cannot live in Stage 2.
# It lives here, as a separate stage keyed on a recorded outcome plus the head msg id.
#
# Values are the string form of :class:`spirrow_mindwire.conductor.core.StopReason` members. The
# link is pinned by a test rather than an import: this module is loaded by the sweep CLI, which
# has no business importing the conductor (and its GitHub / MCP dependencies) to read two strings.
#
# ``stalled_to_human`` (T42, the generic stall watchdog) joined on 2026-09-30. Membership is decided
# by what a reason MEANS for this head, not by whether the conductor posted a notice for it:
# every reason here says "running this exact head again achieves nothing". That is the
# definition of a stall (the same head launched :data:`~spirrow_mindwire.conductor.stall.
# STALL_THRESHOLD` times with nothing posted), so leaving it out would manage one terminal state
# by two rules (Einstein, T-silent-stops thread). The criterion is not "has a notice ending in
# ``NEXT: human``": ``no_progress_to_human`` posts nothing and depends on this set to park, and
# ``self_handoff_to_human`` depends on it whenever its notice fails to land.
#
# ``no_handoff_to_human`` joined on 2026-10-03 (T-no-field-no-next-handoff-silent-park). A head
# with neither a ``NEXT:`` line nor a handoff field routes through ``_route``'s ABSENT branch,
# and that branch is decided by the head alone: it reads no control state, so running this exact
# head again yields the same NO_HANDOFF. That is "running this exact head again achieves
# nothing", the criterion above. Before this it was left out, and the sweep re-LAUNCHed such a
# head on every backoff step forever, doing no inference and never resolving. A NO_HANDOFF whose
# notice lands moves the head (to a ``NEXT: human`` notice that Stage 1 skips anyway); one whose
# notice fails to land stops retrying the post, the same property ``self_handoff_to_human``
# already accepts.
#
# ``malformed_handoff`` joined with T-done-disposition-auto-close (design v2.4 msg-8185, boundary
# 2): a refused terminal form is decided by the head alone, exactly like ``no_handoff_to_human``,
# so running the same head again refuses it again. Its notice moves the head when it lands.
# ``go_gate_to_human`` joined with T-naysayer-go-to-implementer-stalls-without-stop-record (Bohr
# msg-11624 D1 / msg-13034 §3): the go waits on a person's approval, which the same head cannot
# produce by running again.
TERMINAL_STOP_REASONS: frozenset[str] = frozenset(
    {
        "go_gate_to_human",
        "malformed_handoff",
        "no_handoff_to_human",
        "no_progress_to_human",
        "self_handoff_to_human",
        "stalled_to_human",
    }
)


#: The terminal reasons a person resolves (an approval), not a machine cause. The stall ledger's
#: ``MACHINE_PARKS`` and the sweep's ``Test-MachineParkReason`` are :data:`TERMINAL_STOP_REASONS`
#: minus this set, so such a park keeps the decision notification (pinned by
#: tests/test_unified_stop_watchdog_pr2b.py::
#: test_the_machine_parks_are_head_skips_terminal_reasons_and_the_wrappers).
PERSON_TERMINAL_STOP_REASONS: frozenset[str] = frozenset({"go_gate_to_human"})


# T-session-board-recover-without-claim-store (Bohr msg-11737 D-1, kept in msg-11741): a run
# that stopped because the session board claim did not clear spawned no role. Deliberately NOT
# in :data:`TERMINAL_STOP_REASONS`: the claim is decided by the board, not by the head, so the
# same head launched again resumes as soon as the blocking row is closed. Nor is its launch
# counted toward the stall watchdog: :func:`commit_terminal` takes back the one
# ``launches_same_head`` step its :func:`commit_launch` added (pinned by
# tests/test_claim_refused_stop.py::test_claim_refused_launch_is_not_counted_toward_stall), or the
# third refused launch would post a STALLED notice ending ``NEXT: human`` and park the thread
# behind a head move again. The backoff (``launch_attempts``) is kept, so a row that stays open
# is retried at most once per backoff cap, with no inference. A string, like
# :data:`TERMINAL_STOP_REASONS`, so the sweep CLI need not import the conductor.
CLAIM_REFUSED_STOP_REASON = "claim_refused"


class Decision(StrEnum):
    """The three possible verdicts for a single candidate on a single tick."""

    LAUNCH = "launch"  # start the conductor on this thread now
    SKIP = "skip"  # do nothing (stop-token — will not launch until the head moves off the stop)
    DEFER = "defer"  # backoff — do not launch yet; try again once the delay has elapsed


@dataclass(frozen=True)
class Verdict:
    """A single decision + its supporting observations, for logging and report-mode audit.

    All fields are populated on every verdict (Stage 1 SKIP included) so a log reader can read the
    reason from one line without conditional formatting.
    """

    decision: Decision
    reason: str
    token: str  # normalised (casefolded / separator-normalised); empty string on UNRESOLVED
    token_raw: str | None  # exactly what parse_next_token returned (None on missing / unparseable)
    progressed: bool  # True iff nomination OR control changed vs the record; False otherwise
    attempts_before: int  # launch_attempts value on the record BEFORE this decision
    attempts_after: int  # value the record WOULD carry after committing this LAUNCH (else same)
    delay: timedelta  # the backoff delay that applied (0 on progressed / LAUNCH-no-record)
    eligible_at: datetime | None  # WHEN this thread will next be eligible (LAUNCH: now; else t+d)


@dataclass
class Record:
    """The per-``(project, thread_id)`` state persisted between ticks.

    Deliberately all-observation: every field is "what did we see at time T?", never a derived
    schedule value. Storing ``next_eligible_at`` here would be the wrong choice because it makes
    the record a second source of truth for the backoff schedule — a tuning change to ``BASE`` /
    ``CAP`` would then have to migrate the file too. Recomputing on every :func:`decide` call is
    cheaper than the migration risk (Einstein Objection 2, msg-878).

    Two families of fields, deliberately separated (PR #140 Tier B naysayer round 1):

    - **_at_launch** — the observation as of the last LAUNCH decision. Used by :func:`decide` for
      the ``progressed`` check (a moving nomination or control state relative to the launch
      baseline resets the backoff counter). Recorded for audit + progression semantics.
    - **last_observed_** — the observation as of the last EVALUATION (LAUNCH or not — SKIP,
      DEFER, or a passive re-parse all count). Used by the caller (the CLI) as the cache-hit
      predicate: if the current tick's head_msg_id equals ``last_observed_head_msg_id``, we
      already know what the body says (its nomination is in ``last_observed_nomination``) and no
      re-fetch is needed.

    Splitting the two families is the fix for the round-1 naysayer flaw: without it, a parked
    (``NEXT: human``) or deferring thread's ``head_msg_id_at_launch`` still points at the LAUNCH
    baseline and the cache condition ``rec.head_msg_id_at_launch == current_head`` fails on
    every subsequent tick — the CLI would then re-fetch the body forever, defeating the whole
    caching purpose. Updating ``head_msg_id_at_launch`` on non-LAUNCH observations would in turn
    break the progression semantics (we would lose the launch baseline). The two must be
    separate observations of the same file.

    Fields:
      last_launch_at
          Wall-clock UTC of the last LAUNCH decision this module committed for the thread.
      nomination_at_launch
          The **normalised** NEXT token seen at that launch. Used for the ``progressed`` check.
          Empty string when the last launch had no readable NEXT (fail-open case).
      control_at_launch
          The control state seen at that launch (``run`` / ``supervised`` / ``hold`` / other).
      head_msg_id_at_launch
          The head msg id seen at that launch. Recorded for AUDIT only — never consulted by
          :func:`decide` and never used as the cache-hit predicate (see ``last_observed_...``).
      launch_attempts
          The number of consecutive "no-progress" LAUNCHes ending at ``last_launch_at``. Reset to
          0 on any LAUNCH where ``progressed`` was True. Used to compute the backoff delay.
      head_observed_at
          Wall-clock UTC when the sweep last re-parsed the head body. Independent of
          ``last_launch_at`` because the head can be re-observed (edit detection, HEAD_CACHE_TTL
          re-parse) without a launch. Empty when no re-parse has happened yet.
      last_observed_head_msg_id
          The head msg id we last **observed** for this thread — refreshed on every evaluation,
          LAUNCH or not. This is the cache-hit key. Empty when we have never observed one (a
          record freshly forward-migrated from the pre-observation schema will read empty for
          one tick, harmlessly forcing a re-fetch that self-heals the field).
      last_observed_nomination
          The **normalised** NEXT token we last observed for this thread — refreshed on every
          evaluation. Used by the caller to synthesise the head body on a cache hit
          (``NEXT: {last_observed_nomination}`` re-parses to the same token, so :func:`decide`
          reaches the same verdict without a network fetch).
      terminal_stop_reason / terminal_head_msg_id
          The third family (design §6.2), and the only one written from the conductor's
          **outcome** rather than from a probe: the reason a run terminated and the head it
          terminated on. Set by :func:`commit_terminal` after a run whose reason is in
          :data:`TERMINAL_STOP_REASONS`; cleared by :func:`commit_launch` and by
          :func:`operator_release`. Together they answer
          the one question Stage 2 cannot: "did we already run this exact head and learn that
          running it achieves nothing?"

          This is the one place head msg-id equality is load-bearing, and it does NOT contradict
          the rule stated above for :func:`decide`'s progression check. There, two different
          msg-ids saying ``NEXT: Bohr`` are the same scheduling input, so head-id equality would
          be the wrong progress signal. Here the question is the opposite one — not "has the
          nomination changed?" but "has ANYTHING at all happened since the run that got us
          nowhere?" — and for that, head msg-id is exactly the right key: any new message,
          whatever it says, is new input.
    """

    last_launch_at: datetime | None = None
    nomination_at_launch: str = ""
    control_at_launch: str = ""
    head_msg_id_at_launch: str = ""
    launch_attempts: int = 0
    head_observed_at: datetime | None = None
    last_observed_head_msg_id: str = ""
    last_observed_nomination: str = ""
    terminal_stop_reason: str = ""
    terminal_head_msg_id: str = ""
    # The magickit thread status seen at the last successful fetch (``""`` = never observed or a
    # record written before this field existed). Observation family: refreshed with
    # ``last_observed_nomination`` and fed back to :func:`decide` on a cache hit, when no fetch
    # runs and the status would otherwise be invisible. ``""`` fails open in Stage 0.
    last_observed_status: str = ""
    # T42 stall watchdog: how many LAUNCHes in a row were committed on ``head_msg_id_at_launch``,
    # counting the latest one. Launch family: :func:`commit_launch` INCREASES it (+1 on the
    # same head, back to 1 on a different head); :func:`commit_terminal` takes that step back
    # after a ``claim_refused`` run (:data:`CLAIM_REFUSED_STOP_REASON`) and only then; and only
    # :func:`operator_release` — an operator's release request applied by the sweep's own
    # ``decide`` — resets it to 0 whatever its value
    # (T-terminal-stop-clear-keeps-same-head-launch-count, design v3.1 msg-11801). A DEFER, SKIP,
    # park, any other outcome or an observation leaves it alone, so a backoff tick can never move
    # the stall threshold (Bohr, T-silent-stops thread, instruction 1). Pinned by ``tests/
    # test_head_skip_release.py::test_commit_terminal_and_observation_never_move_the_count``.
    # It is keyed on ``head_msg_id_at_launch`` and deliberately NOT on
    # ``last_observed_head_msg_id``, which moves on every evaluation. An observed count of this
    # module's own actions, not a derived schedule value, so it fits the all-observation rule
    # above (Einstein Objection 2). ``0`` = never launched, or a record written before the field
    # existed.
    launches_same_head: int = 0
    # The journal of the operator release this record last had applied (design v3.1 D4''), or
    # ``None``. Written by :func:`operator_release` in the same atomic state write as the release
    # itself, so the pre-release record (``prior_record``) and the first ``applied_at`` survive a
    # crash between that write and the ``applied/<request_id>.json`` audit file. The ``applied``
    # directory is the audit record of truth; this is only the copy that bridges that gap.
    # Carried by :func:`commit_observation` / :func:`commit_terminal`; dropped by
    # :func:`commit_launch`, whose caller refuses to launch while its audit file is missing.
    release_journal: dict[str, Any] | None = None
    # T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3, msg-12957): why the last run
    # on this head spawned nothing because the session board claim did not clear, or ``None``.
    # ``{"verdict": str, "holders": [{"uuid": str, "class": str}, ...], "head_msg_id": str}`` with
    # no token in it. Outcome family: :func:`commit_terminal` sets it on a ``claim_refused`` run
    # that named its verdict and clears it on every other outcome; :func:`commit_launch` drops it
    # (the new run's own outcome replaces it); an observation and an operator release carry it.
    # The stop board reads it only while its ``head_msg_id`` is the thread's current head. Pinned
    # by tests/test_claim_refusal_reason.py::test_refusal_is_set_and_cleared_with_the_outcome.
    terminal_claim_refusal: dict[str, Any] | None = None
    # T-role-lane-starves-under-one-launch-per-tick (design v4, Bohr msg-12272 / msg-12270 /
    # msg-12268): did the head at ``last_observed_head_msg_id`` carry the column-zero
    # ``MERGE-SELF:`` line (:func:`~.gate_records.is_merge_self_relay`)? Observation family,
    # refreshed with ``last_observed_nomination``: a cache hit synthesises ``NEXT: <token>`` and so
    # cannot see the mark, and this is what the cache replays instead. It feeds only the sweep's
    # role-lane ORDER (``turn_class``); no decision of this module reads it. ``False`` = not seen,
    # never observed, or a record written before the field existed (all read as ``normal``).
    last_observed_merge_self: bool = False


# --- Parser --------------------------------------------------------------------------------------
#
# The parser MUST NOT consult a roster — that is the whole "fail-open on unknown persona" contract.
# ``parse_next_token`` (from :mod:`.handoff`) already handles: last-line wins, parenthetical gloss
# stripped, trailing punctuation stripped. This module adds the ADR-2026-05-29-11 normalisation
# (lowercase + separator normalisation) so equality comparisons across launches survive cosmetic
# reformatting (``Bohr`` vs ``bohr`` vs ``Bohr`` with a trailing space).

_SEP_RE = re.compile(r"[\s_-]+")


def _normalize_token(name: str) -> str:
    """Normalise a persona / stop-token name for equality comparison (ADR-2026-05-29-11).

    The normalisation is deliberately **weak**: casefold, collapse any run of whitespace /
    underscore / hyphen to a single ``-``, and strip. Two personas that differ only in casing or
    separator style are treated as the same target (which is the right thing: they are the same
    intended handoff written slightly differently). This does not merge distinct personas — the
    normalisation is injective on the alphabet of names ADR-2026-05-29-11 allows.
    """
    if not name:
        return ""
    return _SEP_RE.sub("-", name.strip()).casefold()


def parse_head_token(body: str, *, posted_at: datetime | None = None) -> str:
    """Return the normalised NEXT token for a head message body, or ``""`` when UNRESOLVED.

    UNRESOLVED covers three cases treated identically by :func:`decide`: (a) no ``NEXT:`` line at
    all, (b) a ``NEXT:`` line whose token is empty or unparseable, (c) any other reason
    ``parse_next_token`` returned ``None``. All three fall through Stage 1 (they are not in
    :data:`STOP_TOKENS`) and Stage 2 fails open into LAUNCH — the sweep sees a live-looking thread
    it cannot interpret and tries the conductor rather than silently parking it (Obj3 spirit).

    An ACCEPTED terminal form (``STOP: done``, or ``BLOCKED-ON:`` above ``NEXT: <wake>``) reads as
    ``none`` (T-done-disposition-auto-close, design v2.4): it stops the loop the way ``NEXT: none``
    did, Stage 1 SKIPs it through :data:`STOP_TOKENS` unchanged, and the head cache — which keeps
    only this token — replays it as ``NEXT: none`` and SKIPs again.

    A REFUSED terminal form (``handoff.TerminalView.REFUSED``: a broken form, or any new form
    while ``handoff.ACCEPT_NEW_FORMS`` is off) is UNRESOLVED, whatever its ``NEXT:`` says. Its
    token may be a stop token — ``BLOCKED-ON: pr a/b#1`` above ``NEXT: none`` reads ``none`` —
    and reading it would park the head silently (PR #531 gate msg-8201). As UNRESOLVED it
    LAUNCHes, the conductor posts the MALFORMED notice that moves it, and the stop is terminal
    (``malformed_handoff``), so the same head is not launched twice; the cache replays ``""``,
    which Stage 1b keeps parked.

    A legacy ``NEXT: none`` that the boundary-5 cutoff refuses (``posted_at`` at or after
    ``handoff.NONE_MALFORMED_AFTER``, or unknown while a cutoff is set) is UNRESOLVED for the same
    reason: the conductor resolves it as MALFORMED (``legacy_none_after_cutoff``) and posts the
    notice, through the same LAUNCH path as a refused terminal form. With no cutoff (the shipped
    5-A value) ``posted_at`` changes nothing.

    A ``NEXT: operator`` the operator cutoff retires (``handoff.OPERATOR_MALFORMED_AFTER``,
    T-retire-operator-identity-and-scope-next-fermi msg-8935 §1) is UNRESOLVED by the same
    reasoning: ``operator`` is a stop token, and parking a retired head on it would keep the
    ``operator_retired`` notice from ever being posted. So is a ``HUMAN-TASK:`` form the grammar
    refuses: its token is ``human``, which Stage 1 would otherwise SKIP unconditionally. Both
    LAUNCH, the conductor posts the notice that moves the head, and the cache replays ``""``.
    """
    view = terminal_form_view(body)
    if view is TerminalView.SETTLES:
        return NONE_TOKEN
    if view is TerminalView.REFUSED:
        return ""
    if none_refused_after_cutoff(body, posted_at=posted_at):
        return ""
    if operator_refused_after_cutoff(body, posted_at=posted_at):
        return ""
    if human_task_refused(body):
        return ""
    raw = parse_next_token(body)
    if raw is None:
        return ""
    return _normalize_token(raw)


# --- Judgment -----------------------------------------------------------------------------------


def _backoff_delay(attempts: int) -> timedelta:
    """The required delay for the ``attempts``th consecutive no-progress launch.

    ``attempts == 0`` (a first launch, or a launch after progress) has delay 0. ``attempts == 1``
    is BASE, ``attempts == 2`` is 2·BASE, ..., all capped at CAP. Never overflows — Python's
    ``timedelta`` accepts any int, and ``min(..., CAP)`` guarantees a bounded output even for
    absurdly large attempts (test #11 exercises attempts == 1000).
    """
    if attempts <= 0:
        return timedelta(0)
    # Cap the exponent to avoid needless multiplication on absurd inputs (still functionally
    # equivalent because the result is min()-capped at CAP anyway; this just avoids feeding a
    # 2**1000 multiplier into timedelta arithmetic).
    exponent = min(attempts - 1, 32)
    delay = BASE * (2**exponent)
    return delay if delay < CAP else CAP


def decide(
    *,
    now: datetime,
    head_msg_id: str,
    head_body: str,
    control_state: str,
    record: Record | None,
    thread_status: str = "",
    posted_at: datetime | None = None,
) -> Verdict:
    """The two-stage predicate, preceded by the Stage 0 thread-status gate.

    ``posted_at`` is the head's posting time (boundary 5, :func:`parse_head_token`); on a
    head-cache replay the caller passes :data:`CACHED_TOKEN_POSTED_AT`.

    ``now`` is the wall-clock UTC of this evaluation, injected so the caller can time-travel in
    tests. ``head_msg_id`` / ``head_body`` come from the sweep's probe. ``control_state`` is the
    project's current control state as the sweep observed it this tick (or ``""`` when the probe
    could not read it — the fail-open case). ``record`` is the persisted state for this thread, or
    ``None`` when the thread has never launched. ``thread_status`` is the magickit thread status
    (``""`` when unknown — the fail-open case; Stage 0 then decides nothing).

    :func:`decide` is pure — it never touches the record. The caller is responsible for calling
    :func:`commit_launch` on a LAUNCH before actually starting the conductor process (the
    "session-start-before write" contract that survives a 4H forced kill: even if the launched
    session dies, the record has already been written with attempts+1, so the backoff floor
    applies to the retry).
    """
    token = parse_head_token(head_body, posted_at=posted_at)
    raw = parse_next_token(head_body)

    # --- Stage 0: thread-status judgment. Reads NOTHING but the status string. ---------------
    #
    # Runs before Stage 1 because it answers a prior question: not "who is nominated?" but "can
    # this thread take a message at all?". A finished thread refuses the post only AFTER the
    # role session has spent its inference, so a head that says ``NEXT: Bohr`` on a resolved
    # thread is not a launch but a paid-for discard. Fail-open: ``""`` / unknown → fall through.
    # The reason carries the status itself so the wrapper log does not mislabel ``superseded``
    # as ``resolved`` (Einstein advisory 2).
    if is_terminal_status(thread_status):
        return Verdict(
            decision=Decision.SKIP,
            reason=f"thread-{thread_status}",
            token=token,
            token_raw=raw,
            progressed=False,
            attempts_before=record.launch_attempts if record else 0,
            attempts_after=record.launch_attempts if record else 0,
            delay=timedelta(0),
            eligible_at=None,
        )

    # --- Stage 1: stop-token judgment. Reads NOTHING but the token. --------------------------
    #
    # Written as a set-membership test (not an ``if token == 'none' or token == 'human'`` branch)
    # so the closed-set invariant is visible: this is the ONLY place the head-skip cache can
    # return SKIP, and expanding it requires editing STOP_TOKENS. Any downstream code that
    # short-circuits SKIP on other conditions is a bug (see test #13).
    if stage1_skips(head_body, posted_at=posted_at):
        return Verdict(
            decision=Decision.SKIP,
            reason="stop-token",
            token=token,
            token_raw=raw,
            progressed=False,
            attempts_before=record.launch_attempts if record else 0,
            attempts_after=record.launch_attempts if record else 0,
            delay=timedelta(0),
            eligible_at=None,
        )

    # --- Stage 1b: terminal-outcome judgment (design §6.2). Reads the recorded outcome, the
    # head msg id and the token vs its launch baseline, and NOTHING else. -----------------------
    #
    # A run that ended in :data:`TERMINAL_STOP_REASONS` learned that this exact head goes
    # nowhere. Until the head moves, re-launching buys another identical nothing. Stage 2 cannot
    # express that — its backoff is a rate floor that never terminates, which is correct for a
    # thread that is merely slow and wrong for one that is finished until a person acts.
    #
    # Deliberately a SEPARATE stage rather than an addition to :data:`STOP_TOKENS`: that set is
    # closed on purpose (a nomination the sweep must not chase), and widening it would put a
    # scheduling outcome into a vocabulary about handoff targets. The two skip surfaces stay
    # independent, and each keeps its own reason string in the verdict.
    #
    # ``attempts`` is preserved, not reset: the record still says how many times this thread was
    # launched without progress, which is the audit trail for how long the spin ran before it was
    # terminated. It is simply no longer the input to a retry.
    #
    # Edits (T-no-field-no-next-handoff-silent-park). An edit keeps the msg id, so the msg-id test
    # alone would keep an edited head parked forever: a human who adds ``NEXT: <role>`` to a parked
    # comment would be stranded with no further alert. The park therefore also requires the
    # current token to equal the token the parked run was launched on
    # (``nomination_at_launch``, a launch-family field that neither ``commit_terminal`` nor
    # ``commit_observation`` overwrites). When an edit has changed the token, the park is passed
    # through and Stage 2 sees ``token != nomination_at_launch`` as progress and LAUNCHes; that
    # LAUNCH's ``commit_launch`` clears the terminal fields, so there is no loop. The condition
    # applies to every terminal reason, because each one has the same edit gap.
    #
    # Limits worth stating outright:
    # - An edit is only seen when the body is re-read, which happens when the cached parse ages
    #   out (``HEAD_CACHE_TTL``, 60 min). Until then the cached token is unchanged and the head
    #   stays parked. Posting a new comment moves the msg id and is picked up on the next tick.
    # - An empty token never passes through. ``""`` is also what a failed fetch synthesises
    #   (fail-open), and treating it as an edit would turn every fetch failure on a parked
    #   thread into a paid LAUNCH. This is the same guard as Stage 2's disjunct 3. The cost:
    #   an edit that REMOVES the ``NEXT:`` line stays parked, and re-running it could only
    #   produce a NO_HANDOFF anyway.
    # - A record with no launch baseline (``last_launch_at is None``, e.g. a terminal outcome
    #   recorded on a record the sweep never launched) has no launch token to compare against,
    #   so there is no evidence of an edit and the park holds.
    if (
        record is not None
        and record.terminal_stop_reason in TERMINAL_STOP_REASONS
        and record.terminal_head_msg_id != ""
        and record.terminal_head_msg_id == head_msg_id
        and (record.last_launch_at is None or token == "" or token == record.nomination_at_launch)
    ):
        return Verdict(
            decision=Decision.SKIP,
            reason=f"terminal-stop:{record.terminal_stop_reason}",
            token=token,
            token_raw=raw,
            progressed=False,
            attempts_before=record.launch_attempts,
            attempts_after=record.launch_attempts,
            delay=timedelta(0),
            eligible_at=None,
        )

    # --- Stage 2: time judgment. Reads the record; output is LAUNCH or DEFER only. ---------
    #
    # First-launch case: no record → LAUNCH immediately. The sweep has never tried this thread
    # under the new predicate and there is no data to defer against.
    if record is None or record.last_launch_at is None:
        return Verdict(
            decision=Decision.LAUNCH,
            reason="no-prior-record",
            token=token,
            token_raw=raw,
            progressed=False,
            attempts_before=0,
            attempts_after=1,
            delay=timedelta(0),
            eligible_at=now,
        )

    # Progress = the environment moved since we last observed it. Three disjuncts, all needed:
    #
    #   1. ``token != nomination_at_launch``: the nomination has changed since the last LAUNCH
    #      baseline. This is the primary "spin has ended" signal — and it also catches a
    #      fail-open recovery (a prior LAUNCH with head_fetched=False committed an empty
    #      baseline; a subsequent successful fetch with any real token trips this).
    #   2. ``control_state != control_at_launch``: control routing has changed since the last
    #      LAUNCH — a hold-then-run transition, for example, routes a naysayer→implementer
    #      handoff differently.
    #   3. BOTH ``token`` and ``last_observed_nomination`` are populated AND they differ: the
    #      nomination has changed since the last OBSERVATION (which includes SKIPs and DEFERs,
    #      not only LAUNCHes). This is the park→resume detector (Tier B naysayer round 3, PR
    #      #140): if a spinning thread on ``NEXT: bohr`` is parked by an operator posting
    #      ``NEXT: human`` and later resumed to the same ``NEXT: bohr``, disjuncts 1 & 2 are
    #      both False (baseline is still bohr / unchanged control), but the intermediate
    #      ``human`` observation lives in ``last_observed_nomination`` — disjunct 3 fires,
    #      backoff resets, LAUNCH is immediate. Without this disjunct, the operator's
    #      intervention would be invisible and the resumed thread would eat the remainder of
    #      the pre-park backoff (up to CAP = 60 min).
    #
    #      BOTH empty-guards are load-bearing:
    #      - ``last_observed_nomination != ""``: no observation to compare against — a hand-
    #        constructed test record or a never-actually-observed thread. Empty-vs-something
    #        is not progress; disjunct 1 already fires when it should (empty baseline vs a real
    #        token = fail-open recovery).
    #      - ``token != ""``: **this is the Tier B naysayer round-4 fix.** On a persistent
    #        network outage, ``commit_launch(head_fetched=False)`` preserves the prior
    #        observation (the round-2 anti-poisoning rule) while ``decide()`` sees a
    #        synthesised empty ``token`` from the failed fetch. Without this guard, disjunct 3
    #        would then read ``"" != <preserved observation>`` = True on every subsequent
    #        failed-fetch tick, reset the backoff to 0, and launch on every tick forever —
    #        exactly the degenerate loop the module was written to prevent. Requiring
    #        ``token != ""`` recognises that a fail-open synthetic empty is not a real
    #        observation of movement and therefore is not eligible to trip disjunct 3. Disjunct
    #        1 still catches the genuine "fail-open recovery" case (a successful fetch of a
    #        real token against the empty baseline committed at the last fail-open LAUNCH).
    #
    # Head msg-id is deliberately NOT read here — the spec-degeneracy failure was precisely a
    # moving head with unchanged nomination+control, and trusting head msg-id would reintroduce
    # it. Head msg-id is stored in the record for AUDIT only.
    progressed = (
        token != record.nomination_at_launch
        or control_state != record.control_at_launch
        or (
            token != ""
            and record.last_observed_nomination != ""
            and token != record.last_observed_nomination
        )
    )

    attempts_before = record.launch_attempts
    # Progressed launches reset the backoff counter to 0 BEFORE they add themselves — so the next
    # committed launch's attempts value is 1 (the current one, at the fresh series).
    attempts_next_series = 0 if progressed else attempts_before
    delay = _backoff_delay(attempts_next_series)
    ready_at = record.last_launch_at + delay

    # Time check is skipped when ``delay == 0`` (i.e. progressed or fresh series). Two reasons,
    # in order of importance:
    #   1. **Invariant preservation**: the human-approved "a progressing thread never backs off"
    #      contract requires that ``progressed=True`` always LAUNCHes with no delay. Without this
    #      guard, a system-clock backward jump between ticks (e.g. an NTP correction) makes
    #      ``now < ready_at = last_launch_at + 0 = last_launch_at`` true, and the thread DEFERs
    #      instead of LAUNCHing — silently violating the invariant until the wall clock catches
    #      up (Tier B naysayer round 5, PR #140).
    #   2. **Semantic clarity**: DEFER means "waiting on backoff". A ``delay=0`` DEFER is a
    #      contradiction in terms — there is no backoff to wait on. Structurally exempting
    #      this from the time check removes an entire class of self-inconsistent verdicts.
    if delay > timedelta(0) and now < ready_at:
        return Verdict(
            decision=Decision.DEFER,
            reason="backoff",
            token=token,
            token_raw=raw,
            progressed=progressed,
            attempts_before=attempts_before,
            # A DEFER does NOT consume an attempt — the eventual LAUNCH will (see commit_launch).
            attempts_after=attempts_before,
            delay=delay,
            eligible_at=ready_at,
        )

    # LAUNCH. attempts_after is what the caller should write on commit — the "next series" plus
    # one (this launch is the (attempts_next_series+1)th).
    return Verdict(
        decision=Decision.LAUNCH,
        reason="progressed" if progressed else "backoff-elapsed",
        token=token,
        token_raw=raw,
        progressed=progressed,
        attempts_before=attempts_before,
        attempts_after=attempts_next_series + 1,
        delay=delay,
        eligible_at=now,
    )


def commit_launch(
    *,
    now: datetime,
    head_msg_id: str,
    verdict: Verdict,
    control_state: str,
    head_fetched: bool = True,
    prior_record: Record | None = None,
    thread_status: str = "",
    merge_self: bool = False,
) -> Record:
    """Build the Record to persist BEFORE actually starting the conductor session.

    "Before starting" is the whole discipline that makes the wrapper survive a forced-kill: if we
    wrote the record AFTER the session returned, a session killed at PT4H (or by any OS-level
    stop) would leave ``last_launch_at`` unchanged and the next tick would compute the same "not
    yet backed off" verdict — a tight loop instead of a backoff. Writing before the session start
    means the launch is *reported* even if the session dies mid-flight (test #10).

    ``head_fetched`` distinguishes the two LAUNCH paths (Tier B naysayer round 2, PR #140):

    - **``head_fetched=True``** — the body was successfully re-fetched this tick. The
      observation fields (``last_observed_head_msg_id`` / ``last_observed_nomination``) are
      populated with the fresh values, so the very next tick can cache-hit without another fetch.
    - **``head_fetched=False``** — the LAUNCH is fail-open on a **failed** body fetch. The
      observation fields must NOT be populated with the unreliable current values (writing
      ``last_observed_nomination=""`` from an empty synthesised body would poison the cache: the
      next 60 min of ticks would synthesise ``NEXT: `` and either bypass a real ``NEXT: human``
      SKIP or ignore progress under the same head msg id). Prior observation values are carried
      forward from ``prior_record`` if present (or empty on a never-observed thread).

    Only meant to be called when ``verdict.decision is Decision.LAUNCH``. The caller decides
    whether to actually persist (report-mode does not); this helper only constructs the value.
    """
    if verdict.decision is not Decision.LAUNCH:
        raise ValueError(
            f"commit_launch called with non-LAUNCH verdict: {verdict.decision.value!r} "
            "(only LAUNCH commits a new record — DEFER and SKIP leave the record unchanged)"
        )
    if head_fetched:
        # The observation this tick is reliable; adopt it as the cache-hit key.
        obs_head_msg_id = head_msg_id
        obs_nomination = verdict.token
        obs_at: datetime | None = now
        obs_status = thread_status
        obs_merge_self = merge_self
    else:
        # Fail-open LAUNCH on a failed fetch — the observation-side of the record must NOT move
        # (empty observation would poison the cache for HEAD_CACHE_TTL). Carry forward whatever
        # the prior record had; if there is no prior record, the observation fields stay empty
        # and the next tick will cache-miss (correctly) and re-fetch.
        obs_head_msg_id = prior_record.last_observed_head_msg_id if prior_record else ""
        obs_nomination = prior_record.last_observed_nomination if prior_record else ""
        obs_at = prior_record.head_observed_at if prior_record else None
        obs_status = prior_record.last_observed_status if prior_record else ""
        obs_merge_self = prior_record.last_observed_merge_self if prior_record else False
    # T42: the same-head run grows only when this launch is on the head the last launch was on.
    # An empty head id (the probe could not say) never grows it — an unknown head is not evidence
    # of a stall, and a false STALLED would park a live thread.
    if (
        prior_record is not None
        and head_msg_id
        and prior_record.head_msg_id_at_launch == head_msg_id
    ):
        launches_same_head = prior_record.launches_same_head + 1
    else:
        launches_same_head = 1
    # ``release_journal`` is not carried either: by the time a launch is committed its audit file
    # exists (``scripts/head_skip_decide.py`` refuses the commit otherwise), so the copy has done
    # its job.
    # The terminal fields are deliberately NOT carried forward: a LAUNCH means the head moved off
    # whatever we terminated on (or an operator forced one), so the old outcome no longer
    # describes this thread. Leaving them set would make the NEXT run's own outcome ambiguous —
    # is the record's terminal head the one we just ran, or a stale one from two heads ago?
    return Record(
        last_launch_at=now,
        nomination_at_launch=verdict.token,
        control_at_launch=control_state,
        head_msg_id_at_launch=head_msg_id,
        launch_attempts=verdict.attempts_after,
        head_observed_at=obs_at,
        last_observed_head_msg_id=obs_head_msg_id,
        last_observed_nomination=obs_nomination,
        last_observed_status=obs_status,
        launches_same_head=launches_same_head,
        last_observed_merge_self=obs_merge_self,
    )


def commit_observation(
    *,
    now: datetime,
    head_msg_id: str,
    token: str,
    record: Record | None,
    thread_status: str = "",
    merge_self: bool = False,
) -> Record:
    """Update the observation fields for a NON-LAUNCH evaluation (SKIP, DEFER, or passive re-parse).

    Refreshes exactly the observation-side fields — ``last_observed_head_msg_id``,
    ``last_observed_nomination``, ``head_observed_at`` — and leaves the launch-baseline fields
    (``_at_launch`` + ``launch_attempts`` + ``last_launch_at``) untouched.

    When ``record`` is ``None``, an initial record is minted with empty launch-baseline fields
    (never-launched thread) and populated observation fields. This handles the parked-and-
    never-launched case: a thread whose very first evaluation is a SKIP on ``NEXT: human``
    would otherwise have no persisted state, cache-miss on every subsequent tick, and re-fetch
    forever — the exact failure that started this fix (Tier B naysayer round 2, PR #140).

    Preserving the launch baseline (when it exists) is what keeps the backoff / progressed
    semantics correct — a DEFER that overwrote ``nomination_at_launch`` would make the next
    tick's ``progressed`` check read against the DEFER'd observation instead of the last actual
    LAUNCH, and the counter would stop climbing at attempts=1 forever. Fixed in round 1.
    """
    if record is None:
        # Never-launched thread whose first evaluation is a SKIP or a DEFER. There is no launch
        # baseline to preserve; write an initial record with only observation fields set. The
        # next evaluation can cache-hit against these — and if it becomes a LAUNCH, commit_launch
        # will fill in the launch baseline while the observation stays fresh.
        return Record(
            head_observed_at=now,
            last_observed_head_msg_id=head_msg_id,
            last_observed_nomination=token,
            last_observed_status=thread_status,
            last_observed_merge_self=merge_self,
        )
    return Record(
        last_launch_at=record.last_launch_at,
        nomination_at_launch=record.nomination_at_launch,
        control_at_launch=record.control_at_launch,
        head_msg_id_at_launch=record.head_msg_id_at_launch,
        launch_attempts=record.launch_attempts,
        head_observed_at=now,
        last_observed_head_msg_id=head_msg_id,
        last_observed_nomination=token,
        last_observed_status=thread_status,
        last_observed_merge_self=merge_self,
        # Carried, not dropped. An observation is not an outcome: the SKIP this function is most
        # often called after IS the terminal skip, so rebuilding the record without these two
        # fields would erase the terminal state on the very next tick and re-open the retry loop
        # this stage exists to close.
        terminal_stop_reason=record.terminal_stop_reason,
        terminal_head_msg_id=record.terminal_head_msg_id,
        # Launch family — an observation never moves it (T42).
        launches_same_head=record.launches_same_head,
        # Carried: an unaudited release must survive to the next decide, which completes it.
        release_journal=record.release_journal,
        # Carried: an observation is not an outcome (the backoff DEFER after a refusal is one).
        terminal_claim_refusal=record.terminal_claim_refusal,
    )


def commit_terminal(
    *,
    reason: str,
    head_msg_id: str,
    record: Record | None,
    claim_refusal: dict[str, Any] | None = None,
) -> Record:
    """Record that a conductor run ended on ``head_msg_id`` with a terminal ``reason``.

    Phase 3 of the sweep protocol (design §6.2), called AFTER the session returns — unlike
    :func:`commit_launch`, which must be called before it. The asymmetry is intended: a launch
    has to be recorded even if the session is killed mid-flight, whereas a terminal outcome by
    definition only exists once there is an outcome to read.

    A ``reason`` outside :data:`TERMINAL_STOP_REASONS` **clears** the terminal fields rather than
    raising. Every other stop reason is a statement that this head is still live (``human``
    parks on a stop token, ``ci_wait`` is waiting on GitHub, ``hold`` is the operator's), and the
    honest record for those is "no terminal outcome" — leaving a stale one set would keep a
    thread parked on an outcome that has since been superseded. Giving the caller one
    unconditional call to make after every run is also what keeps the wrapper simple enough to
    get right.

    One reason also moves the launch family: :data:`CLAIM_REFUSED_STOP_REASON` takes back the
    ``launches_same_head`` step of the launch it ends (never below 0), because a refused claim
    spawned nothing and is not evidence that this head stalls.

    ``claim_refusal`` (``{"verdict", "holders"}``, see :attr:`Record.terminal_claim_refusal`) is
    kept, with ``head_msg_id``, only on a :data:`CLAIM_REFUSED_STOP_REASON` run that named its
    verdict; every other call clears the field, so a refusal never outlives the run it describes.
    """
    terminal = reason in TERMINAL_STOP_REASONS
    refusal: dict[str, Any] | None = None
    if reason == CLAIM_REFUSED_STOP_REASON and claim_refusal and claim_refusal.get("verdict"):
        refusal = {
            "verdict": str(claim_refusal["verdict"]),
            "holders": [dict(h) for h in claim_refusal.get("holders") or []],
            "head_msg_id": head_msg_id,
        }
    base = record if record is not None else Record()
    launches_same_head = base.launches_same_head
    if reason == CLAIM_REFUSED_STOP_REASON:
        launches_same_head = max(0, launches_same_head - 1)
    return Record(
        last_launch_at=base.last_launch_at,
        nomination_at_launch=base.nomination_at_launch,
        control_at_launch=base.control_at_launch,
        head_msg_id_at_launch=base.head_msg_id_at_launch,
        # Preserved (design §6.2: "attempts カウンタは記録として残す"). The counter is the audit
        # trail of how long the spin ran; it is simply no longer the input to a retry.
        launch_attempts=base.launch_attempts,
        head_observed_at=base.head_observed_at,
        last_observed_head_msg_id=base.last_observed_head_msg_id,
        last_observed_nomination=base.last_observed_nomination,
        last_observed_status=base.last_observed_status,
        last_observed_merge_self=base.last_observed_merge_self,
        terminal_stop_reason=reason if terminal else "",
        terminal_head_msg_id=head_msg_id if terminal and head_msg_id else "",
        # Launch family — an outcome moves it only to take back a refused claim's launch (above).
        # Resetting it to 0 is :func:`operator_release`'s job alone; doing it here would reset it
        # after every run, because the sweep calls this unconditionally (design msg-11795 D0).
        launches_same_head=launches_same_head,
        # Carried: an unaudited release must survive to the next decide, which completes it.
        release_journal=base.release_journal,
        terminal_claim_refusal=refusal,
    )


# --- Operator release (T-terminal-stop-clear-keeps-same-head-launch-count, design v3.1) ---------
#
# An operator who has removed the cause of a terminal park asks for a release by dropping a
# request file (``scripts/head_skip_decide.py --mode request-release``); the sweep's own
# ``decide`` applies it, so ``head_skip.json`` keeps its single writer. These two pure functions
# are the part of that path that touches a Record. ``RELEASES_SHIPPED`` in that script can turn
# the path off again: while it is False, the script refuses requests and ``decide`` applies none.

#: Longest ``reason`` a release request keeps (design msg-11795 D1).
RELEASE_REASON_MAX_CHARS = 500


def sanitize_release_reason(reason: str) -> str:
    """``reason`` as one line: no newlines or backticks, at most
    :data:`RELEASE_REASON_MAX_CHARS` characters."""
    flat = " ".join(reason.replace("`", "'").split())
    if len(flat) > RELEASE_REASON_MAX_CHARS:
        flat = flat[: RELEASE_REASON_MAX_CHARS - 1] + "…"
    return flat


def release_precondition_failure(record: Record | None, expect_head_msg_id: str) -> str | None:
    """Why a release expecting ``expect_head_msg_id`` must not apply to ``record``, or ``None``.

    The count is keyed on ``head_msg_id_at_launch``, so the operator's head has to be that one;
    when a terminal park is recorded, its head has to match too (design msg-11795 D2). A record
    that is not parked is accepted: resetting the count before the next failure is a legitimate
    release.
    """
    if record is None:
        return "no head_skip record for this thread"
    if not expect_head_msg_id:
        return "expect_head_msg_id is empty"
    if record.head_msg_id_at_launch != expect_head_msg_id:
        return (
            f"expect_head_msg_id {expect_head_msg_id!r} != head_msg_id_at_launch "
            f"{record.head_msg_id_at_launch!r}"
        )
    if record.terminal_head_msg_id and record.terminal_head_msg_id != expect_head_msg_id:
        return (
            f"expect_head_msg_id {expect_head_msg_id!r} != terminal_head_msg_id "
            f"{record.terminal_head_msg_id!r}"
        )
    return None


def operator_release(*, record: Record, journal: dict[str, Any]) -> Record:
    """The record after an operator release: count 0, terminal park cleared, journal attached.

    Everything else is kept — the ``*_at_launch`` baseline (``head_msg_id_at_launch`` stays, so
    the next launch on the same head counts 0+1=1), ``launch_attempts`` (backoff is out of scope,
    msg-11795 D3) and the observation family. The count restarts from 0; it is still a count of
    launches, not of failures: the launch that reaches :data:`~.stall.STALL_THRESHOLD` stands
    down before the role runs (design v2 D3').
    """
    return Record(
        last_launch_at=record.last_launch_at,
        nomination_at_launch=record.nomination_at_launch,
        control_at_launch=record.control_at_launch,
        head_msg_id_at_launch=record.head_msg_id_at_launch,
        launch_attempts=record.launch_attempts,
        head_observed_at=record.head_observed_at,
        last_observed_head_msg_id=record.last_observed_head_msg_id,
        last_observed_nomination=record.last_observed_nomination,
        last_observed_status=record.last_observed_status,
        last_observed_merge_self=record.last_observed_merge_self,
        terminal_stop_reason="",
        terminal_head_msg_id="",
        launches_same_head=0,
        release_journal=dict(journal),
        # Carried: a release lifts a terminal park; it says nothing about the session board.
        terminal_claim_refusal=record.terminal_claim_refusal,
    )


def can_reuse_cached_parse(record: Record | None, head_msg_id: str, now: datetime) -> bool:
    """Is the cached parse in ``record`` still valid for the current ``head_msg_id`` and ``now``?

    Two conditions, both required:

    1. **Cache-hit predicate**: the head msg id we last *observed* (not last *launched*) equals
       the current head msg id. Any change (a new msg posted since we last looked) invalidates
       the cache: we must fetch and re-parse.
    2. **TTL predicate**: the observation is not stale. If :attr:`HEAD_CACHE_TTL` has elapsed
       since the last observation, an edit-in-place could have replaced the body under the same
       msg id; the sweep re-fetches to catch it.

    A ``None`` record or an unset ``last_observed_head_msg_id`` fails both: nothing cached.
    An empty ``head_msg_id`` is treated as unknown — we cannot compare against nothing, so we
    fetch (fail-open on the observability side).

    3. **Token-sufficiency predicate** (T-operator-task-lane D0, Bohr msg-7408): a cache hit is
       served by synthesising ``NEXT: <cached token>`` as the body, which reproduces Stage 1
       only for a token whose verdict depends on the token alone. A member of
       :data:`BODY_DEPENDENT_STOP_TOKENS` does not qualify: :func:`stage1_skips` reads the whole
       body for it, and the synthesised one-line body never satisfies it. Measured: well-formed
       ``NEXT: operator`` heads (msg-7364 / 7365 / 7369) SKIPped on the tick that fetched, then
       fell through to Stage 2 on every cache-hit tick within the TTL and LAUNCHed at CAP — 49-53
       launches on one unchanged head. Such a head is therefore always re-fetched.
    """
    if record is None or not head_msg_id or not record.last_observed_head_msg_id:
        return False
    if record.last_observed_head_msg_id != head_msg_id:
        return False
    if record.last_observed_nomination in BODY_DEPENDENT_STOP_TOKENS:
        return False
    return not needs_head_reparse(record, now)


def needs_head_reparse(record: Record | None, now: datetime) -> bool:
    """Should the sweep re-fetch the head body even if the head msg-id is unchanged?

    A ``None`` record is the never-launched case: the sweep has to fetch the body anyway (there is
    nothing cached to reuse). An unset ``head_observed_at`` (record present but no re-parse
    stamped) is the same — no cached parse, no TTL to compare. Otherwise, re-parse when the
    :attr:`HEAD_CACHE_TTL` has elapsed since the last observation.

    This is the ONLY automatic recovery path when the operational premise "head msg-id changes on
    every intervention" is broken. It is 60 min, not one tick, because it is the safety-net, not the
    fast path: it must be tight enough that a real edit cannot sit indefinitely, but loose enough
    that a well-behaved (edit-free) intervention pattern does not pay per-tick fetch cost.
    """
    if record is None or record.head_observed_at is None:
        return True
    return (now - record.head_observed_at) >= HEAD_CACHE_TTL


# --- Persistence -------------------------------------------------------------------------------
#
# The state file is JSON-serialisable so the PowerShell wrapper can co-inhabit the ``state/``
# directory alongside heads.json / quarantine.json / evaluated.json (all of which are JSON of
# the same shape family). Two helpers convert Record ↔ dict so callers (a CLI wrapper, tests) can
# work with plain hashtable shapes without importing the dataclass.


def record_to_json(record: Record) -> dict[str, Any]:
    """Serialise a :class:`Record` to a JSON-safe dict.

    Datetimes serialise as ISO 8601 strings (UTC ``+00:00``), matching the convention used by the
    sweep wrapper's other state files. Missing timestamps stay ``None`` (JSON ``null``) rather
    than empty strings — the JSON reader distinguishes them so the round trip is exact.
    """
    out: dict[str, Any] = {
        "last_launch_at": _iso(record.last_launch_at),
        "nomination_at_launch": record.nomination_at_launch,
        "control_at_launch": record.control_at_launch,
        "head_msg_id_at_launch": record.head_msg_id_at_launch,
        "launch_attempts": int(record.launch_attempts),
        "head_observed_at": _iso(record.head_observed_at),
        "last_observed_head_msg_id": record.last_observed_head_msg_id,
        "last_observed_nomination": record.last_observed_nomination,
        "terminal_stop_reason": record.terminal_stop_reason,
        "terminal_head_msg_id": record.terminal_head_msg_id,
        "last_observed_status": record.last_observed_status,
        "launches_same_head": int(record.launches_same_head),
    }
    # Only when set, so a record that never had a release serialises exactly as before.
    if record.release_journal is not None:
        out["release_journal"] = record.release_journal
    if record.terminal_claim_refusal is not None:
        out["terminal_claim_refusal"] = record.terminal_claim_refusal
    # Only when set, for the same reason: a record that never saw a MERGE-SELF head is unchanged.
    if record.last_observed_merge_self:
        out["last_observed_merge_self"] = True
    return out


def record_from_json(data: dict[str, Any] | None) -> Record | None:
    """Deserialise a JSON dict back to a :class:`Record`.

    A ``None`` input yields ``None`` (the "no record" case). A dict with missing fields yields a
    Record with defaults for the missing fields — this is the forward-compatibility path for a
    file written by an older version of this module (e.g. an old file with no
    ``last_observed_head_msg_id`` reads empty for that field, and the CLI's cache-hit predicate
    fails once, forcing one fetch that then self-heals the field). ISO 8601 timestamps parse via
    :func:`datetime.fromisoformat` (Python 3.11 handles the trailing ``Z`` and ``+00:00``).
    """
    if data is None:
        return None
    return Record(
        last_launch_at=_parse_iso(data.get("last_launch_at")),
        nomination_at_launch=str(data.get("nomination_at_launch") or ""),
        control_at_launch=str(data.get("control_at_launch") or ""),
        head_msg_id_at_launch=str(data.get("head_msg_id_at_launch") or ""),
        launch_attempts=int(data.get("launch_attempts") or 0),
        head_observed_at=_parse_iso(data.get("head_observed_at")),
        last_observed_head_msg_id=str(data.get("last_observed_head_msg_id") or ""),
        last_observed_nomination=str(data.get("last_observed_nomination") or ""),
        terminal_stop_reason=str(data.get("terminal_stop_reason") or ""),
        terminal_head_msg_id=str(data.get("terminal_head_msg_id") or ""),
        last_observed_status=str(data.get("last_observed_status") or ""),
        # A record written before T42 has no such key: read it as 0 (never counted), which can
        # only under-count a stall, never invent one.
        launches_same_head=int(data.get("launches_same_head") or 0),
        release_journal=(
            dict(data["release_journal"]) if isinstance(data.get("release_journal"), dict) else None
        ),
        # A record written before this field existed reads ``None``: no refusal is known.
        terminal_claim_refusal=(
            dict(data["terminal_claim_refusal"])
            if isinstance(data.get("terminal_claim_refusal"), dict)
            else None
        ),
        # Only a JSON ``true`` reads as seen; anything else (absent, a string) is ``False``.
        last_observed_merge_self=data.get("last_observed_merge_self") is True,
    )


def verdict_to_json(verdict: Verdict) -> dict[str, Any]:
    """Serialise a :class:`Verdict` to a JSON-safe dict for report-mode output.

    ``delay`` and ``eligible_at`` are the "display / audit" fields Bohr's spec calls out: they are
    included in every verdict so a report-mode reader can see what backoff was in force, without
    the record having to persist them. See the module docstring on why derivation-only values do
    not go in the record.
    """
    return {
        "decision": verdict.decision.value,
        "reason": verdict.reason,
        "token": verdict.token,
        "token_raw": verdict.token_raw,
        "progressed": bool(verdict.progressed),
        "attempts_before": int(verdict.attempts_before),
        "attempts_after": int(verdict.attempts_after),
        "delay_seconds": verdict.delay.total_seconds(),
        "eligible_at": _iso(verdict.eligible_at),
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        # Ensure UTC — an unaware datetime is treated as UTC (that is the wrapper's convention
        # for its state files; see ConvertTo-UtcInstant in the sweep wrapper).
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


# Report-mode toggle. The sweep wrapper reads this env var and passes the mode through to the
# decision CLI; the CLI in turn skips persistence (never writes state) when the mode is "report".
# Named here so it appears in `git grep` alongside the predicate that its state file backs.
REPORT_MODE_ENV: str = "MINDWIRE_HEADSKIP_MODE"
REPORT_MODE_VALUE: str = "report"


__all__ = [
    "BASE",
    "BODY_DEPENDENT_STOP_TOKENS",
    "CACHED_TOKEN_POSTED_AT",
    "CAP",
    "HEAD_CACHE_TTL",
    "RELEASE_REASON_MAX_CHARS",
    "REPORT_MODE_ENV",
    "REPORT_MODE_VALUE",
    "STOP_TOKENS",
    "Decision",
    "Record",
    "Verdict",
    "_normalize_token",
    "can_reuse_cached_parse",
    "commit_launch",
    "commit_observation",
    "decide",
    "needs_head_reparse",
    "operator_release",
    "parse_head_token",
    "record_from_json",
    "record_to_json",
    "release_precondition_failure",
    "sanitize_release_reason",
    "stage1_skips",
    "verdict_to_json",
]
