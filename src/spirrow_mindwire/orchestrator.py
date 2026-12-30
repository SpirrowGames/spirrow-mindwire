"""PR-review orchestrator — WIRING_ALLOWLIST_SPEC §A.2 (T20 → ADR-19 driver-化).

Event-driven trigger for the naysayer's Tier B gate (ADR-07 §2.2): when a develop→main PR is
opened, :meth:`PrReviewOrchestrator.fire_pr_review` opens a ``T-pr-review-<repo>-<n>`` chatroom
thread carrying the PR ref and **drives the review directly** via
:class:`~spirrow_mindwire.naysayer.pr_review.NaysayerPrReviewDriver` — it runs the deterministic
CI-gate, has the independent Gemini judge the diff (Lexora one-shot), posts the critique to the
thread, and submits the GitHub PR review.

ADR-2026-06-04-19 (driver-化 unify): the PR-gate is **no longer a registry RoleAdapter**, so the
review no longer goes through the watcher → dispatcher round-trip (the registry's sole
``NAYSAYER_QUALIFIED`` adapter is the design-time ``NaysayerSdkAdapter``). The orchestrator owns
the chatroom transport (open thread + post critique); the driver owns the judging-behavior + the
deterministic guards (CI-gate / verdict / T22 submit). No webhook (inconsistent with the
Tailscale-only egress); the trigger is invoked by whoever opens the develop→main PR (the main
chain / a ``scripts/naysayer_review.py`` run / a future PR-event hook).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from .conductor.gate_records import (
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP,
    MERGE_SELF_INSTRUCTION,
    MERGE_WAIT_LINE,
    RECEIVING_TERMINAL,
    RELAY_AUTHOR,
    RelayRoute,
    carries_advisory,
    decide_relay_route,
    is_receiving_thread,
    prior_advisory_approvals,
    render_ci_hold_marker,
    render_merge_self_line,
    render_relay_heading,
    render_verdict_base_marker,
)
from .conductor.handoff import (
    HUMAN_TOKEN,
    NONE_TOKEN,
    OPERATOR_TOKEN,
    PR_REVIEW_TOKEN,
    parse_next_token,
    refused_by_terminal_form,
    settles_by_terminal_form,
)
from .design_conditions import DesignConditionsPolicy
from .github.client import CiState, CiStatus, GitHubReviewClient, PrRef, ReviewEvent, parse_pr_ref
from .magickit.client import MagickitMcpError, McpToolCaller, ThreadResolvedError
from .naysayer.pr_review import NaysayerPrReviewDriver, PrReviewOutcome, parse_objections
from .value_objects import Role, ThreadRef

logger = logging.getLogger(__name__)

_DEFAULT_THREAD_PREFIX = "T-pr-review-"
_DEFAULT_OWNER = "orchestrator"
_DEFAULT_NAYSAYER_AUTHOR = "naysayer-pr-review"


class ThreadIdCollisionError(RuntimeError):
    """A PR-review thread id is already taken by a *different* PR.

    Raised instead of writing into the other PR's ledger. The gate fails loudly
    and produces nothing rather than appending a critique to a thread whose title,
    history and close-predicate belong to something else.
    """


def _qualified_thread_id(prefix: str, pr: PrRef) -> str:
    """``T-pr-review-<repo>-<n>`` — the repo is *in* the id, not assumed around it.

    The previous id was ``T-pr-review-<n>``, justified in a comment by "the chatroom
    is per-project, so a PR number is project-unique for a single-repo project — not
    the case today". That condition stopped holding without anyone noticing: one
    chatroom project now carries PR-gate threads for four repos, and PR numbers are
    only unique *within* a repo. Since ``_open_thread`` treats "already exists" as
    success, the resulting id clash would not have raised — it would have appended
    one repo's critique to another repo's thread.

    The repo is lower-cased so that the same repo written two ways
    (``Spirrow-VoxelWorld`` / ``spirrow-voxelworld``) cannot open two ledgers for
    one PR; GitHub repo names are case-insensitive for identity. That repo was
    renamed to the lower-cased spelling on 2026-09-11, which does not retire the
    folding: the ids built here were always lower-cased, but the *inputs* still
    arrive both ways — chatroom titles and PR refs written before the rename, and
    anything a caller types today.

    The owner is deliberately *not* in the id: it would make every id half again as
    long for a distinction that only bites across organisations. That is a premise
    too — but unlike the old one it is not left to a comment: two different PRs
    landing on one id is checked at open time and raises
    :class:`ThreadIdCollisionError`. If that ever fires for a cross-org repo-name
    clash, the fix is to extend this function with ``pr.owner``.
    """
    return f"{prefix}{pr.repo.lower()}-{pr.number}"


@dataclass(frozen=True)
class _ThreadSubject:
    """What a lookup at a review-thread id found — **three** answers, not two.

    ``absent`` (nothing there, the id is free), ``about this PR`` (ours, reuse it)
    and ``exists but says nothing about which PR it is`` are genuinely different
    facts, and the third is not the first. Collapsing it into "absent" made
    :meth:`PrReviewOrchestrator._resolve_thread_id` report an occupied id as free,
    so the clash surfaced only at open time — i.e. after a Gemini review had been
    produced and paid for, which is exactly what resolving early exists to avoid.

    ``pr is None`` while ``exists`` is true is never treated as a match, so an
    unrecognised thread is still never written into.
    """

    exists: bool
    pr: PrRef | None

    @property
    def label(self) -> str:
        """How to name what is sitting on the id, in an error a human reads."""
        return self.pr.slug if self.pr is not None else "an unidentifiable PR"


_NO_THREAD = _ThreadSubject(exists=False, pr=None)


def _same_pr(found: PrRef | None, pr: PrRef) -> bool:
    """Whether a thread's PR ref denotes the same pull request as ``pr``.

    Case-insensitive on owner/repo, because the *id* is built from a lower-cased
    repo: ``Spirrow-VoxelWorld#12`` and ``spirrow-voxelworld#12`` land on one
    thread id by construction. Comparing case-sensitively there would report a
    thread as colliding with itself and turn an idempotent re-fire into a hard
    failure — and both spellings are in live use in the chatroom's titles. The
    repo's own name is the lower-cased one since 2026-09-11; the titles written
    before that rename are what keep the other spelling live.
    """
    if found is None:
        return False
    return (
        found.number == pr.number
        and found.repo.lower() == pr.repo.lower()
        and found.owner.lower() == pr.owner.lower()
    )


def _legacy_thread_id(prefix: str, pr: PrRef) -> str:
    """``T-pr-review-<n>`` — the pre-qualification id.

    Kept only so a PR whose gate already opened a thread under the old scheme keeps
    writing to it instead of sprouting a second, disjoint ledger mid-review. It is
    reused *only* when that thread is verifiably about this same PR. Deletable once
    no unqualified PR-gate thread is still live.
    """
    return f"{prefix}{pr.number}"


@dataclass(frozen=True)
class _ResolvedThread:
    """The id this PR's gate writes to, **and whether its thread is already there**.

    ``exists`` is not a convenience. Resolving the id already had to read the far
    end to prove the id is free or ours, and dropping that answer is what made the
    ordinary re-review path (an open PR that got another push) open a thread it had
    just been told was open: a guaranteed "already exists" failure, caught by the
    collision handler, which then re-read the very same thread to find out whose it
    was. Three round-trips to relearn what the first one returned, and the race
    handler standing in for normal control flow — so a genuine race and a re-review
    became indistinguishable in the logs. Carrying the bit forward leaves the race
    handler for races.
    """

    thread_id: str
    exists: bool


class PrReviewOrchestrator:
    """Opens a ``T-pr-review-<repo>-<n>`` thread + drives the naysayer PR-review driver (§A.2)."""

    def __init__(
        self,
        mcp: McpToolCaller,
        *,
        driver: NaysayerPrReviewDriver,
        owner: str = _DEFAULT_OWNER,
        thread_prefix: str = _DEFAULT_THREAD_PREFIX,
        naysayer_author: str = _DEFAULT_NAYSAYER_AUTHOR,
        design_conditions: DesignConditionsPolicy | None = None,
    ) -> None:
        # T-naysayer-conditional-proceed-on-small-fixmin. ``None`` (and any project the policy
        # does not name) leaves ``driver.review`` called exactly as before; a project that
        # enabled conditional proceed gets a per-review check of its design conditions.
        self._design_conditions = design_conditions
        self._mcp = mcp
        self._driver = driver
        self._owner = owner
        self._thread_prefix = thread_prefix
        self._naysayer_author = naysayer_author

    # The class-local ``_call`` helper #150 added is gone: envelope→exception now
    # lives one layer down in :func:`~spirrow_mindwire.magickit.client.parse_tool_result`
    # (T-error-envelope-read-as-data DoD #2). Keeping a duplicate here after the
    # boundary raise would mean two places to maintain the same contract and one of
    # them silently going stale — the exact pattern msg-1115 §4 asked to remove.

    async def fire_pr_review(
        self,
        *,
        project: str,
        pr_ref: str,
        design_thread: str,
        implementer: str | None,
        title: str | None = None,
    ) -> tuple[ThreadRef, PrReviewOutcome, dict[str, Any]]:
        """Open the review thread for a develop→main PR and drive the naysayer review.

        The thread id is **PR-derived and deterministic** — ``T-pr-review-<repo>-<n>`` — so there
        is no max+1 numbering to race (Tier C decide msg-459, resolving the Tier B leak-vs-race
        flip-flop). Returns the thread's :class:`ThreadRef` and the
        :class:`~spirrow_mindwire.naysayer.pr_review.PrReviewOutcome`. Raises ``ValueError`` if
        ``pr_ref`` is unparseable; the driver fail-closes (raises) on an unreachable Lexora/GitHub
        or an empty review, so a failed review is never silently treated as a pass.

        ``design_thread`` — the thread this gate was fired *from* — is required: ledger post and
        design-thread relay happen in this one call, so a caller cannot fire without saying where
        the verdict lands. The relay used to belong to the conductor, so every caller that was not
        one (a hand-run ``scripts/naysayer_review.py``) silently relayed nothing. Validated before
        the review is paid for (:meth:`_validate_design_thread`). The relay message is the third
        return value so the conductor dispatches the implementer on the critique, not on its own
        pr-review trigger (Tier B msg-567 #1).

        ``implementer`` — the persona to hand a REQUEST_CHANGES verdict to, or ``None`` when the
        caller could not resolve one. Required kwarg with no default (T-hand-fired-gate-cannot-
        name-the-implementer msg-3885): the previous default of ``None`` let ``scripts/naysayer_
        review.py`` silently pass nothing, so a manual RC verdict routed to ``NEXT: human`` and
        parked the design thread. Callers resolve it via
        :func:`~.conductor.roster.derive_identity_by_role`; ``None`` here is the honest signal
        that the roster had zero or several implementer personas, and the relay routes to
        ``NEXT: human`` (fail-safe, unchanged from the pre-refactor ``""`` sentinel).
        """
        pr = parse_pr_ref(pr_ref)
        if pr is None:
            raise ValueError(
                f"unparseable PR ref: {pr_ref!r} (expected 'owner/repo#n' or a PR URL)"
            )

        # Deterministic, PR-derived thread id (Tier C decide msg-459): no max+1 numbering, so there
        # is no compute→defer-open TOCTOU window (Tier B round-2 msg-457) and re-firing the same PR
        # reuses its one thread. Resolved (and validated) *before* the review runs, not at post
        # time: an unusable id should cost nothing, whereas failing after `driver.review` would
        # throw away a paid-for Gemini judgement. Only reads happen here, so the thread itself is
        # still opened lazily (msg-453: no abandoned empty thread on a transient remote error).
        resolved = await self._resolve_thread_id(project=project, pr=pr)
        thread_id = resolved.thread_id
        await self._validate_design_thread(project=project, design_thread=design_thread)
        await self._preflight_loop_state(
            project=project, design_thread=design_thread, pr_ref=pr_ref
        )
        title = title or f"PR review (develop→main) — {pr_ref}"
        propose = (
            f"naysayer review request — develop→main PR {pr_ref}\n\n"
            "Independent naysayer: the CI-gate runs first; if CI is green the diff is "
            "reviewed and a GitHub PR review (Approve / Request-changes) is submitted. "
            "An objection returns the change to the proposer/implementer fix loop; an "
            "approve is the necessary condition for Takahito's merge GO (Tier C)."
        )
        thread_ref = ThreadRef(
            project_id=project,
            thread_id=thread_id,
            chatroom_uri=f"magickit://chatroom/thread/{thread_id}",
        )

        # Nothing to open when resolving already found this PR's thread — the re-review path.
        # Reading `exists` here is what keeps the "already exists" handler in `_open_thread` a
        # race handler: it is now reached only when the id was free at resolve time.
        opened = resolved.exists

        async def post_critique(body: str) -> str:
            # Open the thread LAZILY — only once there is a critique to put in it, and only if it
            # is not already there. The driver calls this exactly once, after a review is produced.
            # Opening durable chatroom state up-front (before the fallible Lexora/GitHub calls
            # inside driver.review) would leave an abandoned empty review thread on every transient
            # remote error (Tier B msg-453).
            # Posted as the naysayer; the driver calls this before the GitHub submission.
            nonlocal opened
            if not opened:
                await self._open_thread(
                    project=project, thread_id=thread_id, title=title, propose=propose, pr=pr
                )
                opened = True
            try:
                result = await self._mcp.call_tool(
                    "chatroom_post_message",
                    {
                        "project": project,
                        "thread_id": thread_id,
                        "msg_type": "report",
                        "author": self._naysayer_author,
                        "content": body,
                        # D-1 (T-dispatched-turn-gets-one-message). This is the Tier B
                        # verdict — the single most gate-relevant message the harness
                        # writes — and it recorded ``role: null`` 346 times out of 346
                        # (live corpus, 2026-08-16). The claim is honest: this body IS
                        # the independent naysayer's critique, relayed verbatim.
                        #
                        # Whether it RECORDS depends on ``self._naysayer_author`` being
                        # a registered magickit identity with ``naysayer`` in its
                        # allowed_roles; an unregistered author has its role dropped and
                        # still posts. So this supplies the value and the registration is
                        # a magickit-side fact to confirm, not something this repo can
                        # assert. Read the posted message back to know which happened.
                        "role": Role.NAYSAYER.value,
                    },
                )
            except ThreadResolvedError as exc:
                # W3 (T-sweeper-posts-into-resolved-thread-blocks-r2-deploy Bohr
                # msg-536): the review thread got resolved between our review
                # start and now — the async-verdict race Einstein msg-531
                # Objection 2 named. The critique cannot land here as a
                # chatroom record, but the PRIMARY artifact of this gate is
                # the GitHub PR review submitted by :meth:`_submit_review`,
                # which the driver runs AFTER ``post_critique`` returns. So
                # the correct disposition is (from W4b's three options):
                # (1) an alternative durable surface that reaches the
                # intended reader — the GitHub PR review, which is the
                # reader's primary surface anyway. Swallow here so the
                # driver continues to :meth:`_submit_review`; log at WARNING
                # so the operator sees why the chatroom record is missing.
                # Non-retryable (msg-536 W5) so no retry loop; terminal for
                # this thread. Never itself posted into a chatroom thread
                # (msg-534 W4a — posted into the same thread it would 409
                # again; posted into a different thread it is out-of-context).
                logger.warning(
                    "pr-review chatroom record dropped (thread %r resolved): %s. "
                    "Primary artifact (GitHub PR review) will still be submitted; "
                    "no retry — refusal is terminal for this thread.",
                    thread_id,
                    exc,
                )
                # T-gate-review-submit-failure-handling Q4-A: post_critique returns the
                # chatroom msg_id so the driver's :class:`ReviewReceipt` can carry it.
                # A dropped chatroom record has no id — return "" so the receipt is still
                # well-formed; the order invariant is enforced by the receipt's presence,
                # not the id value (a receipt with an empty id still proves post_critique
                # ran before _submit_review).
                return ""
            # Return the chatroom msg_id so the driver's ``ReviewReceipt`` can carry it
            # (T-gate-review-submit-failure-handling DESIGN v3 Q4-A: the (post → submit)
            # order is proven by the receipt, which requires the id of the message we
            # relayed). An unparseable / missing id becomes "", which is still a valid
            # receipt — it just weakens the audit trail for that one post; the order
            # invariant is enforced by the receipt's presence, not its id value.
            msg = result.get("msg") if isinstance(result, dict) else None
            if isinstance(msg, dict):
                return str(msg.get("msg_id") or "")
            if isinstance(result, dict):
                return str(result.get("msg_id") or "")
            return ""

        async def read_review_thread() -> list[tuple[str, str]]:
            """Return (author, body) for each message in the review thread (chatroom-replay).

            Used by the driver's replay pass (T-gate-review-submit-failure-handling
            DESIGN v3 §3-3) to look for a previously-posted-but-never-submitted verdict.
            Returns ``[]`` when the thread does not yet exist (a first-review case has
            nothing to replay), or when the read itself fails.
            """
            if not opened:
                # First review — nothing to replay against. Do NOT open the thread just to
                # read from it (Tier B msg-453: no abandoned empty threads).
                return []
            try:
                payload = await self._mcp.call_tool(
                    "chatroom_get_thread",
                    {"project": project, "thread_id": thread_id, "mode": "full"},
                )
            except MagickitMcpError:
                # Fail-quiet on read: a broken read here should not stop the sweep — the
                # driver treats an empty message list as "no replay candidate" and falls
                # through to a normal review, which is the safe direction.
                return []
            if not isinstance(payload, dict):
                return []
            messages = payload.get("messages") or []
            out: list[tuple[str, str]] = []
            for m in messages:
                if not isinstance(m, dict):
                    continue
                author = str(m.get("author") or "")
                body = str(m.get("content") or "")
                # Only naysayer-authored posts are replay candidates — every other
                # message in the thread (opener, human notes) is by construction not a
                # verdict, so the footer parser would reject it anyway. Filtering here
                # keeps the per-message work in the driver bounded.
                if author == self._naysayer_author:
                    out.append((author, body))
            return out

        resolver = (
            self._design_conditions.resolver(
                self._mcp, project=project, pr_owner=pr.owner, pr_repo=pr.repo
            )
            if self._design_conditions is not None
            else None
        )
        if resolver is None:
            outcome = await self._driver.review(
                pr, post_critique=post_critique, read_review_thread=read_review_thread
            )
        else:
            outcome = await self._driver.review(
                pr,
                post_critique=post_critique,
                read_review_thread=read_review_thread,
                design_conditions=resolver,
            )
        relay = await self._post_design_relay(
            project=project,
            design_thread=design_thread,
            pr_ref=pr_ref,
            outcome=outcome,
            implementer=implementer,
        )
        return thread_ref, outcome, relay

    async def _validate_design_thread(self, *, project: str, design_thread: str) -> None:
        """Reject an unusable relay destination BEFORE the review is paid for (D-2).

        Same phase as :meth:`_resolve_thread_id`, for the reason written four lines above its
        call site: an unusable id must cost nothing, whereas failing after ``driver.review``
        throws away a paid-for Gemini judgement and an irreversible GitHub review.

        The ledger check is a **grammar**, not ``startswith(self._thread_prefix)``. Measured over
        every chatroom thread (msg-2772: 667 threads, 17 projects, all statuses), 354 ids match
        the grammar and **all 354 are ledgers**; legitimate design threads matching it: **0**.
        ``startswith`` instead refuses two live design threads --
        ``T-pr-review-threads-outlive-their-prs`` and ``T-pr-review-thread-id-not-repo-qualified``.
        Judging by whether the opener names a PR ref refuses *this* thread, whose opener msg-2748
        cites ``SpirrowGames/spirrow-mindwire#235``. Every ledger id this class mints ends in
        the PR number (:func:`_qualified_thread_id` / :func:`_legacy_thread_id`), hence digits.
        """
        if not design_thread.strip():
            raise ValueError("design_thread is required: the PR-gate relay has no destination")
        if re.fullmatch(rf"{re.escape(self._thread_prefix)}(?:.*-)?\d+", design_thread):
            raise ValueError(
                f"design_thread {design_thread!r} matches the PR-review LEDGER id grammar "
                f"({self._thread_prefix}... ending in digits), so it is read as one. The critique "
                "already goes to the ledger; the design thread is the one this gate was fired "
                "from, and scripts/naysayer_review.py prints the ledger id, so it is the easiest "
                "wrong value to reach for. If this really is a design thread, give it an id that "
                "does not end in digits."
            )
        if not (await self._thread_subject(project=project, thread_id=design_thread)).exists:
            raise ValueError(
                f"design_thread {design_thread!r} does not exist in project {project!r}"
            )

    async def _preflight_loop_state(self, *, project: str, design_thread: str, pr_ref: str) -> None:
        """A-1: refuse a fire whose design thread's head still hands to a role persona.

        T-gate-firing-ignores-loop-state-and-prior-verdicts T3 (msg-694 §6, msg-1623 §1, go
        msg-1624). A head that names a persona (``NEXT: Heisenberg``) is inside the fix loop, so
        the diff the gate would read is not final yet and the fire is wasted (R-A-1, msg-456:
        conclair #21 was fired 3h19m after the proposer had sent it back). Runs right after
        :meth:`_validate_design_thread` for the same reason: a refused fire must cost nothing.

        The head is read with the conductor's own handoff parser and in the order
        ``conductor.handoff`` prescribes for token-only readers -- no second grammar here:

        1. ``refused_by_terminal_form`` -> a broken terminal form; its ``NEXT:`` token is never
           read. **fail-open**: fire, and log why.
        2. ``settles_by_terminal_form`` -> an accepted ``STOP: done`` or ``BLOCKED-ON`` + wake.
           **pass**. The wake persona is NOT read, so a parked head is not mistaken for a
           persona handoff (msg-1622 Obj-1-1).
        3. ``parse_next_token`` is ``pr-review`` / ``human`` / ``none`` -> **pass**.
        4. Any other token -> a persona handoff: log one line (thread, PR, observed state) and
           raise ``ValueError`` before the review is paid for and before the ledger is opened.
        5. Thread unreadable, no message, or no token / the retired ``operator`` token (not a
           persona, and not one of the forms the hand-fire policy names) -> **fail-open**: fire,
           and log why. Never a silent drop (msg-456 §R-A: a silent skip is indistinguishable
           from a forgotten fire).

        ``human`` passes because T3 only mechanises the existing hand-fire policy
        (``scripts/naysayer_review.py``, #249); changing that policy is possible but out of scope.

        Limits, stated rather than hidden: this does NOT check that the PR a ``NEXT: pr-review``
        head names equals ``pr_ref`` (msg-1623 §3), and it narrows but does not close the window
        between a reader seeing the head and the fire (a post can land after this read; no lock
        is taken, msg-1622 Obj-1-3).
        """
        try:
            payload = await self._mcp.call_tool(
                "chatroom_get_thread",
                {"project": project, "thread_id": design_thread, "mode": "full"},
            )
        except Exception as exc:  # fail-open by design (msg-1623 §1 row 5)
            logger.warning(
                "pr-gate A-1 preflight: could not read design thread %r for %s (%s); "
                "firing anyway (fail-open)",
                design_thread,
                pr_ref,
                exc,
            )
            return
        messages = payload.get("messages") if isinstance(payload, dict) else None
        last = messages[-1] if isinstance(messages, list) and messages else None
        body = last.get("content") if isinstance(last, dict) else None
        if not isinstance(body, str):
            logger.warning(
                "pr-gate A-1 preflight: design thread %r has no readable latest message for %s; "
                "firing anyway (fail-open)",
                design_thread,
                pr_ref,
            )
            return
        if refused_by_terminal_form(body):
            logger.warning(
                "pr-gate A-1 preflight: design thread %r head is a refused terminal form for %s; "
                "its NEXT token is not read; firing anyway (fail-open)",
                design_thread,
                pr_ref,
            )
            return
        if settles_by_terminal_form(body):
            return
        token = parse_next_token(body)
        if token is None:
            logger.warning(
                "pr-gate A-1 preflight: design thread %r head carries no NEXT token for %s; "
                "firing anyway (fail-open)",
                design_thread,
                pr_ref,
            )
            return
        folded = token.casefold()
        if folded in (PR_REVIEW_TOKEN, HUMAN_TOKEN, NONE_TOKEN):
            return
        if folded == OPERATOR_TOKEN:
            logger.warning(
                "pr-gate A-1 preflight: design thread %r head is the retired NEXT: %s for %s; "
                "not a persona, firing anyway (fail-open)",
                design_thread,
                token,
                pr_ref,
            )
            return
        logger.warning(
            "pr-gate A-1 preflight REFUSED: design thread %r, PR %s, head NEXT: %s "
            "(a role persona -- the head is still inside the fix loop)",
            design_thread,
            pr_ref,
            token,
        )
        raise ValueError(
            f"design_thread {design_thread!r} head hands to {token!r}, a role persona: the head "
            f"is still inside the fix loop, so {pr_ref} is not ready for the gate (A-1, "
            "T-gate-firing-ignores-loop-state-and-prior-verdicts). Fire once the head reads "
            "NEXT: pr-review / NEXT: human / STOP: done / BLOCKED-ON + wake."
        )

    async def _post_design_relay(
        self,
        *,
        project: str,
        design_thread: str,
        pr_ref: str,
        outcome: PrReviewOutcome,
        implementer: str | None,
    ) -> dict[str, Any]:
        """Post the verdict (+ critique body) into the design thread as the relay author.

        This is where the relay's route is decided (U3', T-tier-c-admission-gate msg-4776): the
        returned dict carries ``"route"`` (:class:`RelayRoute`), which the conductor branches on;
        the post is the human-readable record and the implementer's context (the fix on a RC,
        the advisories to triage on a first advisory APPROVE). Its ``NEXT:`` line is written
        from that same ``route`` and is never re-parsed (no author is trusted; msg-557).

        Reader / fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the intended reader is
        the routed-to participant (implementer or human) in the design thread; on a resolved
        thread the disposition is (1), the GitHub PR review — see the ``ThreadResolvedError``
        handler below.

        The heading names the head SHA the gate reviewed
        (:func:`~spirrow_mindwire.conductor.gate_records.render_relay_heading`). That is not
        decoration: it is the whole of ``gate_admission``'s ``verdict_heads`` input, and without
        it R6 (ALREADY_REVIEWED) cannot tell "a verdict exists on THIS head" from "a verdict
        exists on this PR" — different facts the moment the implementer pushes a fix. So the
        heading MUST use the renderer rather than a local literal: a local literal was what let
        #244 (T-pr-gate-relay-belongs-to-the-conductor msg-2835 §3) drop the ``@ sha`` on merge
        and starve R6 silently — the failure was byte-indistinguishable from the ``head=None``
        case the renderer already handles. ``outcome.head_sha`` (the head the gate actually
        read) is used, not what admission observed a moment earlier, so a push that lands
        between the two is recorded against the diff that was really reviewed.
        """
        # U3' (T-tier-c-admission-gate msg-4774 / msg-4776): the route is decided HERE, once, by
        # :func:`decide_relay_route`, and returned on the relay dict as ``"route"``. The printed
        # ``NEXT:`` and the conductor's branch are both read off that one value, so they cannot
        # disagree (Einstein msg-4775 #2). The design thread's history is read only when it can
        # change the answer — an advisory-carrying APPROVE — so every other verdict costs no
        # extra chatroom call.
        objections = parse_objections(outcome.body).status
        prior: int | None = 0
        if implementer and carries_advisory(outcome.verdict, objections):
            prior = await self._prior_advisory_approvals(
                project=project, design_thread=design_thread, pr_ref=pr_ref
            )
        # D1/D2 (T-gate-relay-routes-develop-approvals-to-human msg-7582): the base decides whether
        # an APPROVE is merged by the loop (MERGE) or waits for the human. Only the base the review
        # itself read, together with the head it reviewed, can authorize MERGE (PR #693 gate round
        # 1 Obj-1): a base read here, after the review, could be a base the PR was retargeted to
        # in between (reviewed against main, now on develop), and MERGE-SELF would then merge a
        # diff no review examined. So the route's input is never a base read here: it is the
        # captured base only (a current-base read on the MERGE route below can only narrow it to
        # the merge wait, never widen it). An outcome that did not capture its base (replay,
        # head-unchanged skip) routes as an unread base — the merge wait,
        # never MERGE — and, carrying no verdict-base marker, is never reused by admission, so the
        # next nomination is reviewed afresh
        # (tests/test_verdict_base_key.py::test_retargeted_approve_never_reaches_merge_self,
        # tests/test_verdict_base_key.py::test_approve_without_captured_base_never_merges).
        base_ref = outcome.base_ref if outcome.head_sha else None
        route = decide_relay_route(
            outcome.verdict, objections, prior, implementer, base_ref, outcome.ci_state
        )
        if route is RelayRoute.MERGE:
            # PR #693 gate round 2 Obj-1: the reviewed base authorizes MERGE only while it is still
            # the PR's base. A PR retargeted between review and relay (reviewed on develop, now on
            # main) would otherwise get MERGE-SELF for a base no review examined. The current base
            # is read here as a CHECK, never as the route's input or the marker's value: a
            # mismatch or an unreadable base drops MERGE to the merge wait, and the marker still
            # names the reviewed base, so admission reviews the moved PR afresh
            # (tests/test_verdict_base_key.py::test_approve_retargeted_to_main_never_merges,
            # tests/test_verdict_base_key.py::test_unreadable_current_base_never_merges).
            # MERGE-SELF's own step 1 re-checks ``baseRefName`` just before the merge.
            current_base = await self._read_base_ref(pr_ref)
            if current_base != base_ref:
                logger.warning(
                    "pr-gate relay: %s was reviewed on base %r but its base is now %r; "
                    "routing the APPROVE to the merge wait",
                    pr_ref,
                    base_ref,
                    current_base,
                )
                route = RelayRoute.HUMAN
        tail: list[str] = []
        if route is RelayRoute.IMPLEMENTER:
            assert implementer  # decide_relay_route never picks IMPLEMENTER without one
            if outcome.verdict is ReviewEvent.APPROVE:
                # T-advisory-triage-text-at-review-cap: on the cap round a push would go to the
                # human, so the cap text says "defer, don't push"; every other APPROVE keeps the
                # pre-cap text unchanged (tests/test_advisory_triage_at_review_cap.py).
                tail.append(
                    ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP
                    if outcome.at_review_cap
                    else ADVISORY_SELF_TRIAGE_INSTRUCTION
                )
            tail.append(f"NEXT: {implementer}")
        elif route is RelayRoute.MERGE:
            # D3: the implementer merges; D5: the column-zero MERGE-SELF line tells 1b the
            # terminal report (merged / closed) is the implementer's to write, not its own.
            assert implementer and outcome.head_sha  # MERGE needs both (see above)
            tail.append(render_merge_self_line(pr_ref, outcome.head_sha))
            tail.append(MERGE_SELF_INSTRUCTION)
            tail.append(f"NEXT: {implementer}")
        elif outcome.verdict is ReviewEvent.APPROVE:
            # An APPROVE that stops at the human is a merge WAIT, not a Tier-C decision (msg-4361).
            tail.append(f"{MERGE_WAIT_LINE}\nNEXT: {HUMAN_TOKEN}")
        else:
            tail.append(f"NEXT: {HUMAN_TOKEN}")
        if is_receiving_thread(design_thread):
            # T-gate-fires-on-review-request v1.1 §A: a review-request receiving thread has no
            # implementer (the conductor passes none) and must not hand a member's PR to the
            # human either. The verdict stands on GitHub; the thread settles.
            route = RelayRoute.HUMAN
            tail = [RECEIVING_TERMINAL]
        # R6 keyed by (head, base) (T-enforce-develop-branch-flow-all-repos v0.2 Obj-1-1, and
        # Einstein msg-11965 Obj-1-1): the marker names ONLY the base the review itself read,
        # together with the head it reviewed (``outcome.base_ref``, from the same
        # ``fetch_pr_base_and_head`` call). A base read here, after the review, could name a base
        # the PR moved to in between and so record a main review as a develop one, so the
        # current-base check on the MERGE route above never feeds the marker. A
        # review that did not capture its base writes no marker, and an unmarked verdict is never
        # reused by admission (tests/test_verdict_base_key.py::
        # test_relay_marks_the_reviewed_base_not_the_moved_one,
        # test_a_review_without_its_base_writes_no_marker). The marker and the route read the
        # same value (``base_ref`` above), so they cannot disagree.
        base_line = f"{render_verdict_base_marker(base_ref)}\n\n" if base_ref else ""
        body = (
            f"{render_relay_heading(pr_ref, outcome.head_sha)}\n\n"
            f"VERDICT: {outcome.verdict.value} (ci={outcome.ci_state.value})\n\n"
            f"{base_line}"
            f"{outcome.body}\n\n" + "\n\n".join(tail)
        )
        # T-pr-event-advances-thread R2: a CI-PENDING hold names its head in a ci-hold marker so
        # 1b (pr_event_advance) can re-fire the gate once CI ends on that head, and so
        # verdict_heads does not count this hold as a review (R11). Only PENDING: UNKNOWN (a
        # token / permission fault) and FAILURE would reproduce the same answer if re-fired.
        # An UNKNOWN hold is still read as a CI wait without the marker (gate_records.ci_wait,
        # T-fix-push-never-regates D2'), and 1b re-fires it only once its own CI read is terminal.
        if outcome.ci_gated and outcome.ci_state is CiState.PENDING and outcome.head_sha:
            body = f"{body}\n\n{render_ci_hold_marker(head=outcome.head_sha)}"
        try:
            result = await self._mcp.call_tool(
                "chatroom_post_message",
                {
                    "project": project,
                    "thread_id": design_thread,
                    "msg_type": "report",
                    "author": RELAY_AUTHOR,
                    "content": body,
                    # No ``role`` here, deliberately (D-1 sweep, T-dispatched-turn).
                    # The other two harness write paths now supply one; this relay does
                    # not, because it holds no role. It is the conductor restating a
                    # verdict the Tier B driver produced elsewhere, and the honest value
                    # for "which role authored this" is none. Claiming ``naysayer``
                    # because the content came from one would put a role stamp on a post
                    # no reviewer wrote — manufacturing exactly the evidence the I-6
                    # invariant exists to make meaningful.
                },
            )
        except ThreadResolvedError as exc:
            # W3 (msg-536): the design thread was resolved while the gate ran. Same
            # **disposition (1)** as ``post_critique`` above, for the reason set out there
            # in full — the GitHub PR review is the primary artifact and reaches the reader
            # regardless (named by number: OBL-CHATROOM-PRODUCER-READER-SURFACE requires
            # each producer to say WHICH of the three it took, Bohr msg-559 MUST-A). The
            # stub keeps the conductor's dispatch path from crashing, and its empty
            # ``msg_id`` is what keeps the drop visible: the conductor fails safe to the
            # human and the driver script exits non-zero (D-5). Non-retryable (msg-536 W5).
            logger.warning(
                "pr-gate design-thread relay dropped (thread %r resolved): %s. "
                "GitHub PR review is the primary artifact and still stands; "
                "no retry — refusal is terminal for this thread.",
                design_thread,
                exc,
            )
            return {"msg_id": "", "author": RELAY_AUTHOR, "content": body, "route": route}
        msg = result.get("msg") if isinstance(result, dict) else None
        msg_id = str(msg.get("msg_id") or "") if isinstance(msg, dict) else ""
        return {"msg_id": msg_id, "author": RELAY_AUTHOR, "content": body, "route": route}

    async def _prior_advisory_approvals(
        self, *, project: str, design_thread: str, pr_ref: str
    ) -> int | None:
        """Count this PR's earlier advisory-carrying APPROVE relays in the design thread.

        ``None`` when the thread cannot be read: :func:`decide_relay_route` then fails to the
        human, because the count that stops an advisory chain (#305) is unknown. The design
        thread was already proven to exist before the review was paid for
        (:meth:`_validate_design_thread`), so a failure here is a transport fault, not a
        missing destination.
        """
        try:
            payload = await self._mcp.call_tool(
                "chatroom_get_thread",
                {"project": project, "thread_id": design_thread, "mode": "full"},
            )
        except MagickitMcpError as exc:
            logger.warning(
                "pr-gate relay: could not read design thread %r to count prior advisory "
                "APPROVEs (%s); routing to the human",
                design_thread,
                exc,
            )
            return None
        if not isinstance(payload, dict):
            return None
        messages = payload.get("messages") or []
        pairs = [
            (str(m.get("author") or ""), str(m.get("content") or ""))
            for m in messages
            if isinstance(m, dict)
        ]
        return prior_advisory_approvals(pairs, pr_ref)

    async def read_base_ref(self, pr_ref: str) -> str | None:
        """Public form of :meth:`_read_base_ref` for the conductor's R6 advisory promotion.

        T-gate-advisory-approve-pr-review-rejected-by-r6 v0.2: the promotion decides the route the
        same way the relay writer does, so it reads the base through the same fail-closed reader.
        """
        return await self._read_base_ref(pr_ref)

    async def _read_base_ref(self, pr_ref: str) -> str | None:
        """The PR's base branch for the relay router, or ``None`` when it cannot be read (D2).

        ``None`` routes an APPROVE to the human (merge-wait), the direction every misread takes.
        Any exception counts: this read can only ever widen what the loop does on its own, so a
        failure of any kind must leave it narrow.
        """
        pr = parse_pr_ref(pr_ref)
        if pr is None:
            return None
        try:
            return await self._driver.fetch_pr_base_ref(pr)
        except Exception as exc:  # fail toward the human, whatever went wrong (msg-7584 #3)
            logger.warning(
                "pr-gate relay: could not read the base of %s (%s); routing the APPROVE to the "
                "human",
                pr_ref,
                exc,
            )
            return None

    async def _resolve_thread_id(self, *, project: str, pr: PrRef) -> _ResolvedThread:
        """Pick the thread id this PR's gate writes to, and prove it is free or ours.

        Order matters. The qualified id is the answer unless an *older* thread for
        this same PR already exists under the pre-qualification scheme, in which
        case the review continues where it started.

        The two ids are judged by different rules, and the difference is the point.
        At the **qualified** id, anything already there that is not provably this
        PR's blocks — including a thread that exists but names no PR, because an id
        under someone else's thread is unusable whether or not we can read who they
        are. At the **legacy** id, the same unreadable thread merely fails to be
        ours: the qualified id is still free, so the gate continues there rather
        than failing. "Is this id usable" and "is this thread mine" are separate
        questions and only the first one is a reason to stop.

        Both answers are returned (:class:`_ResolvedThread`), because deciding which
        id to use *is* deciding whether it already holds a thread — and the caller
        needs that second fact to know whether there is anything left to open.
        """
        qualified = _qualified_thread_id(self._thread_prefix, pr)
        found = await self._thread_subject(project=project, thread_id=qualified)
        if found.exists:
            if not _same_pr(found.pr, pr):
                raise ThreadIdCollisionError(
                    f"thread {qualified!r} in project {project!r} is about {found.label}, "
                    f"not {pr.slug} — refusing to post one PR's review into another's thread"
                )
            return _ResolvedThread(thread_id=qualified, exists=True)

        legacy = _legacy_thread_id(self._thread_prefix, pr)
        if legacy != qualified:
            older = await self._thread_subject(project=project, thread_id=legacy)
            if _same_pr(older.pr, pr):
                return _ResolvedThread(thread_id=legacy, exists=True)
        return _ResolvedThread(thread_id=qualified, exists=False)

    async def _thread_subject(self, *, project: str, thread_id: str) -> _ThreadSubject:
        """What is sitting on ``thread_id``: nothing, this PR, or something unnamed.

        Only an explicit "not found" from the far end counts as *absent*. A call
        that returned **something** describes a thread that exists, so a payload
        this cannot parse is reported as existing-but-unidentified rather than as
        free — guessing "free" there is how an occupied id gets handed to a review.

        That rule was right and was reading the wrong place. conclair states "not
        found" in an error envelope carried by a *successful* response, so the
        ``except`` below never ran and every absent thread arrived here as a payload
        with no ``"thread"`` key — i.e. as the unidentified answer, which blocks. The
        gate therefore refused every PR that did not already own a ledger thread. The
        client's :func:`~spirrow_mindwire.magickit.client.parse_tool_result` now
        turns that envelope into the exception this was always written for.

        Only the thread's **opening** message and its title are read as statements
        of which PR this is. Those are the two the gate itself writes when it opens
        the thread — the review request carries the ref, and so does the title.
        Everything after them is critiques, replies and closing notes, which
        routinely mention *other* PRs ("closing, superseded by owner/repo#99");
        letting any of those speak for the thread makes a passing mention decide
        what the thread is about.

        The two are **not** peers, and which one that makes authoritative is not a
        matter of taste. The opening message is fixed at open time and append-only
        thereafter; the title is caller-supplied (``fire_pr_review`` takes one) and
        is not part of what identifies the thread. So the opener decides, and the
        title is read **only when the opener names no PR at all** — never as a
        competing opinion. Letting the title win over a readable opener meant a
        caller who passed a title naming some *other* PR ("reviewing the fix for
        owner/repo#99") locked this PR out of its own ledger for good: every later
        gate re-read that title, disagreed with itself, and raised
        :class:`ThreadIdCollisionError` over a thread that was this PR's all along.

        The title is nevertheless still read, because dropping it strands threads
        that exist right now. Measured over every ``T-pr-review-<n>`` thread in both
        live gate projects (149 threads: 118 in ``spirrow-voxelworld``, 31 in
        ``spirrow-mindwire``), **four** name their PR in the title and nowhere else
        — ``T-pr-review-162/163/164/166``, all opened by hand rather than by this
        gate, whose opening message says "PR #163" without the ``owner/repo``
        qualification ``parse_pr_ref`` needs. On the same sweep, **zero** threads
        have a title and an opener naming *different* PRs, so the ordering above
        costs nothing today and the fallback is load-bearing today. Those four sit
        on *legacy* ids, where an unidentifiable thread is not an error but a
        fall-through to the qualified id: the gate would open a second ledger for a
        PR that already has one, which is the exact split :func:`_legacy_thread_id`
        exists to prevent.

        The opening message is taken **by the id the thread gives for it**
        (``created_by_msg``: required, and per the chatroom schema "the thread's
        first msg (the propose); it never changes"), not by position in
        ``messages``. Position is not identity: the returned list is filtered by
        ``mode`` — ``summary`` on a *resolved* thread returns only its ``decide``
        msgs — so "first element" there is the thread's closing note, i.e. exactly
        the kind of message excluded above. Asking for the opener by name means a
        payload that does not contain it yields *no* statement (unidentified, which
        blocks) rather than the wrong one (misattributed, which either locks a PR
        out of its own thread or writes its critique into someone else's).

        ``mode="full"`` is therefore requested explicitly: the opener has to be in
        the payload for the thread to be identifiable at all. The earlier
        ``"summary"`` was there to keep a long thread's payload small, but conclair
        filters only when ``status == "resolved"`` — every other state returns the
        full list regardless — so it shrank nothing on the live path (the gate's own
        threads are all still open, issue #147) and dropped the one message that
        matters exactly where it did shrink.
        """
        try:
            payload = await self._mcp.call_tool(
                "chatroom_get_thread",
                {"project": project, "thread_id": thread_id, "mode": "full"},
            )
        except MagickitMcpError as exc:
            if "not found" in str(exc).lower():
                return _NO_THREAD
            raise

        title = ""
        opener = ""
        if isinstance(payload, dict):
            thread = payload.get("thread")
            opening_msg_id = ""
            if isinstance(thread, dict):
                title = str(thread.get("title") or "")
                opening_msg_id = str(thread.get("created_by_msg") or "")
            messages = payload.get("messages")
            # No id for the opener means no message speaks for the thread: an unnamed
            # opener is not grounds for promoting whichever message came back first.
            if opening_msg_id and isinstance(messages, list):
                opener = next(
                    (
                        str(m.get("content") or "")
                        for m in messages
                        if isinstance(m, dict) and m.get("msg_id") == opening_msg_id
                    ),
                    "",
                )

        # parse_pr_ref accepts both `owner/repo#n` and PR URLs, so a thread opened from a
        # URL-shaped ref still compares equal to one opened from a slug.
        subject = parse_pr_ref(opener)
        if subject is None:
            # Reached only when the opener names no PR at all -- the title recovers a
            # thread the gate did not open, it never overrules one it did.
            subject = parse_pr_ref(title)
        return _ThreadSubject(exists=True, pr=subject)

    async def _open_thread(
        self, *, project: str, thread_id: str, title: str, propose: str, pr: PrRef
    ) -> None:
        """Open the review thread, treating an 'already exists' collision as success (idempotent).

        Re-reviewing the same PR reuses its existing thread: conclair rejects a duplicate
        ``thread_id`` with a ``ChatroomIntegrityError`` ("... already exists in project ...",
        returned as an error envelope and surfaced by
        :func:`~spirrow_mindwire.magickit.client.parse_tool_result` as a
        :class:`MagickitMcpError`). Only that condition is swallowed — any other open error
        re-raises (no masking), mirroring the driver's 422→COMMENT fallback. Before the client
        raised on the envelope the refusal was read as a successful open, so *every* refusal
        was swallowed, including the ones this is careful to re-raise.

        The swallow is **conditional on the existing thread being this PR's**. Unconditional,
        it turned an id clash into a silent write into someone else's ledger; conclair accepts
        a ``report`` into a ``resolved`` thread (only ``decide`` is status-gated), so the
        clash would not even have been noisy at the far end. This re-check is not redundant
        with :meth:`_resolve_thread_id`: the review runs between the two, which is ample time
        for another gate to have opened the same thread.

        It is also the *only* way to get here. ``fire_pr_review`` skips the open entirely when
        resolving found this PR's thread already in place, so "already exists" at this point
        means the id was free when the review started and is not free now — a real race, not the
        ordinary re-review of an open PR.
        """
        try:
            await self._mcp.call_tool(
                "chatroom_open_thread",
                {
                    "project": project,
                    "thread_id": thread_id,
                    "title": title,
                    "owner": self._owner,
                    "propose_content": propose,
                    "tags": ["pr-review", "naysayer", "stage3"],
                },
            )
        except MagickitMcpError as exc:
            if "already exists" in str(exc).lower():
                found = await self._thread_subject(project=project, thread_id=thread_id)
                if _same_pr(found.pr, pr):
                    return  # this PR's own thread → re-fire is idempotent
                raise ThreadIdCollisionError(
                    f"thread {thread_id!r} in project {project!r} already exists and is about "
                    f"{found.label}, not {pr.slug}"
                ) from exc
            raise

    async def aclose(self) -> None:
        """Close the PR-review driver's shared HTTP clients (loop teardown).

        The driver is orchestrator-held, not registry-registered (ADR-19 driver-化), so the loop's
        teardown closes it here rather than via the registry's adapter sweep (Tier B #93 round-4).
        """
        await self._driver.aclose()


class MergeBlockedError(RuntimeError):
    """Raised by :func:`require_ci_success` when CI is not green (ADR-16 L2 / D-3)."""

    def __init__(self, status: CiStatus) -> None:
        detail = ", ".join(status.failing) if status.failing else status.state.value
        super().__init__(
            f"merge blocked: CI is not green (state={status.state.value}, "
            f"head={status.head_sha or '?'}: {detail})"
        )
        self.status = status


async def require_ci_success(github: GitHubReviewClient, pr: PrRef) -> CiStatus:
    """Deterministic merge-GO precondition (ADR-2026-06-03-16 L2 / D-3): CI must be SUCCESS.

    The **deterministic** half of the two-condition merge gate: a green CI is a necessary
    condition for merge-GO, checked in code *independently* of the naysayer's (LLM) APPROVE — so a
    mis-firing L1 belt can never let a red PR through. L2 is the authoritative gate; L1 (the
    CI-aware naysayer driver) is the belt. Returns the
    :class:`~spirrow_mindwire.github.client.CiStatus` on success; raises :class:`MergeBlockedError`
    for failure / pending / UNKNOWN (fail-closed).
    """
    status = await github.fetch_ci_status(pr)
    if status.state is not CiState.SUCCESS:
        raise MergeBlockedError(status)
    return status


__all__ = ["MergeBlockedError", "PrReviewOrchestrator", "require_ci_success"]
