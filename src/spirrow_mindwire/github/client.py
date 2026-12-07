"""Async GitHub REST client — Stage 3 naysayer PR review (WIRING_ALLOWLIST_SPEC §A.3).

The PR-review naysayer driver
(:class:`~spirrow_mindwire.naysayer.pr_review.NaysayerPrReviewDriver`)
uses this to (1) fetch a PR's unified diff and (2) submit a PR review
(``APPROVE`` / ``REQUEST_CHANGES``) on the develop→main PR. Auth is a
**repo-scoped fine-grained token** (env spec §4: Contents R/W + PR R/W).
The implementer (author) token is resolved from ``MINDWIRE_GITHUB_TOKEN`` /
``GITHUB_TOKEN`` (:func:`github_token`) = ``takahito-spirrowgames``; the review
side (proposer + naysayer, shared) uses a *separate* identity
(``MINDWIRE_NAYSAYER_GITHUB_TOKEN``, :func:`naysayer_github_token`) =
``spirrowgames-ops`` so its review is author≠approver — GitHub rejects
approving your own PR (T22).

Error policy mirrors :mod:`spirrow_mindwire.lexora.client` / ``phanthand``:
clean typed exceptions, **fail-loud** — any non-2xx becomes a
:class:`GitHubHTTPError`, never a silent empty result. The adapter maps an
unreachable GitHub onto a fail-closed halt (ADR-07 §2.6).

:class:`GitHubClient` does real network I/O and is exercised only by the
``-m manual`` smoke test; the adapter logic is unit-tested against the
:class:`GitHubReviewClient` Protocol (httpx ``MockTransport``).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from ..gate_admission import CheckRow

_DEFAULT_API_BASE = "https://api.github.com"
_DEFAULT_TIMEOUT_SECONDS = 60.0

_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)")
# ``owner/repo#n`` in free text. Two details are load-bearing, and both are about the underscore.
#
# The ref ENDS at "not followed by an alphanumeric", not at ``\b``. ``\b`` is defined by ``\w``,
# and ``\w`` counts ``_`` as a word character, so ``acme/widgets#7_`` — a ref with a Markdown
# emphasis close against it — parsed as no ref at all, while ``acme/widgets#7*`` and
# ``acme/widgets#7.`` parsed fine. Every producer feeding this function is an LLM writing Markdown
# (chatroom messages, thread titles, ``NEXT:`` handoff lines), so a trailing ``_`` is punctuation
# here, never part of a ref. ``#7abc`` is still refused: letters and digits still continue the ref.
#
# The OWNER may not contain ``_``. A GitHub login is alphanumerics and hyphens, so an underscore
# there was never a real owner name — but the class accepted one, which meant an italicised ref
# ``_acme/widgets#7`` silently parsed with owner ``_acme`` and would have fired the gate at a
# repository that does not exist. It now does not match at all, which the callers already treat as
# "no ref" and fail safe on. (``repo`` keeps ``_``: repository names really do contain it.)
_PR_SHORT_RE = re.compile(r"\b([A-Za-z0-9.-]+)/([A-Za-z0-9._-]+)#(\d+)(?![^\W_])")

logger = logging.getLogger(__name__)


def github_token() -> str | None:
    """Resolve the implementer (author) GitHub token from env.

    ``MINDWIRE_GITHUB_TOKEN`` first, then ``GITHUB_TOKEN``. This is the
    implementer (author) identity (``takahito-spirrowgames`` = Heisenberg); it
    deliberately does **not** read the naysayer var, so the author and the
    review-side identities stay separate (T22).
    """
    return os.environ.get("MINDWIRE_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or None


def naysayer_github_token() -> str | None:
    """Resolve the review-side GitHub token — a *separate identity* (T22).

    This is the review-side account (``spirrowgames-ops``), shared by the
    proposer (Bohr) and naysayer (Einstein). GitHub forbids approving your own
    PR, so a formal review must come from a different account than the
    implementer author (``takahito-spirrowgames`` = Heisenberg). Resolves
    ``MINDWIRE_NAYSAYER_GITHUB_TOKEN`` first; if that is not
    provisioned yet it falls back to the shared :func:`github_token` so the
    adapter still functions (the same-identity 422 is then handled by the
    naysayer adapter's COMMENT fallback) — once the distinct token is set, the
    formal APPROVE / REQUEST_CHANGES goes through. The token's scope is the
    caller's concern (env spec: repo-scoped, least privilege); this only resolves
    which identity to authenticate as.

    Logs a warning on fallback so a forgotten token placement is visible rather
    than silent: while falling back, the naysayer runs as the author identity
    (author == approver) and its formal review is blocked / downgraded to a
    COMMENT — "working" but not actually satisfying author≠approver (T22).
    """
    token = os.environ.get("MINDWIRE_NAYSAYER_GITHUB_TOKEN")
    if token:
        return token
    logger.warning(
        "MINDWIRE_NAYSAYER_GITHUB_TOKEN is unset; the naysayer is falling back to "
        "the shared author token and will run as author==approver (self-approval) "
        "until the distinct spirrowgames-ops token is provisioned (T22)."
    )
    return github_token()


class ReviewEvent(StrEnum):
    """A GitHub PR review event (the naysayer's verdict, §A.3)."""

    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"
    COMMENT = "COMMENT"


@dataclass(frozen=True)
class PrRef:
    """A pull-request reference (``owner/repo#number``)."""

    owner: str
    repo: str
    number: int

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


class CiState(StrEnum):
    """Aggregated CI state for a PR head SHA (ADR-2026-06-03-16 §D-4).

    ``UNKNOWN`` is the fail-closed value: any 403 / network / parse failure (or
    a head SHA with no CI runs) maps here, and the naysayer never treats it as
    green. Only ``SUCCESS`` is "CI green".
    """

    SUCCESS = "success"
    FAILURE = "failure"
    PENDING = "pending"
    UNKNOWN = "unknown"


# GraphQL ``StatusState`` → :class:`CiState`, for the fallback read. Only SUCCESS
# maps to green; ERROR joins FAILURE and EXPECTED joins PENDING (a check that is
# expected but has not reported is exactly "not confirmed green yet"). Anything
# absent from this table — including a null rollup — falls to UNKNOWN via the
# caller's ``.get`` default, so a new enum member added upstream fails closed
# rather than being silently read as green.
_GRAPHQL_ROLLUP_STATES: dict[str, CiState] = {
    "SUCCESS": CiState.SUCCESS,
    "FAILURE": CiState.FAILURE,
    "ERROR": CiState.FAILURE,
    "PENDING": CiState.PENDING,
    "EXPECTED": CiState.PENDING,
}


@dataclass(frozen=True)
class CiStatus:
    """CI status for a PR head SHA (ADR-16 L1 / L4)."""

    state: CiState
    head_sha: str | None
    failing: list[str]  # names of failing workflow runs (for the REQUEST_CHANGES body)


class PrResolution(StrEnum):
    """Whether — and how — a PR reference resolved (PR-review sweep S0, msg-2151 D-6).

    The distinction that matters is between a **definite** answer and **no answer**.
    ``NOT_FOUND`` is definite: GitHub says this PR does not exist, so the sweep's
    thread→repo mapping is wrong or the PR is gone, and that is a fact to report.
    ``UNRESOLVABLE`` is the absence of an answer — a 5xx, a rate limit, a dead socket,
    or an auth failure — and the sweep must then neither close nor report, because
    both would be a verdict pronounced on data it never read (D-7, fail-open).

    Collapsing the two is the failure this enum exists to prevent: it would turn every
    transient outage into a permanent-looking debt entry.
    """

    OPEN = "open"
    CLOSED = "closed"
    NOT_FOUND = "not_found"
    UNRESOLVABLE = "unresolvable"


@dataclass(frozen=True)
class PrState:
    """Terminality facts for one PR, as S0 needs them.

    ``closed_at`` is the terminal time for BOTH merged and merely-closed PRs: GitHub
    sets it whenever ``state == "closed"``, and a merged PR is a closed one with
    ``merged == true``. Branching on ``merged_at`` vs ``closed_at`` was an earlier
    draft's unnecessary complication (msg-2151).
    """

    ref: PrRef
    resolution: PrResolution
    closed_at: datetime | None = None
    merged: bool = False
    head_sha: str | None = None
    # GitHub's ``mergeable_state`` (``clean`` / ``dirty`` / ``blocked`` / ``unstable`` /
    # ``unknown`` / ...), verbatim, for an OPEN PR. ``None`` when the payload lacked it.
    # Added for the stall ledger's ``needs_actor`` read (msg-4685 §3); S0 ignores it.
    mergeable_state: str | None = None
    # T-pr-event-advances-thread (1b): the merge commit of a merged PR (GitHub's
    # ``merge_commit_sha``) and the PR body, read off the same single GET so 1b can write
    # "PR #N was merged (sha)" and look for a ``Closes-thread:`` declaration without a
    # second call. ``None`` when the payload lacked them. S0 ignores both.
    merge_commit_sha: str | None = None
    body: str | None = None

    @property
    def slug(self) -> str:
        return self.ref.slug


@dataclass(frozen=True)
class PrMergeFacts:
    """What the gate resume of a MERGE relay reads off REST ``GET /pulls/{n}``, in one call.

    T-guard-i-blocks-post-merge-readonly-checks (Bohr msg-11390 案 A / msg-11392 Obj-1-3).
    Built only by :meth:`GitHubClient.fetch_pr_merge_facts_strict`, which raises instead of
    building one from a payload it could not read, so every field here is a fact GitHub answered.
    ``merge_commit_sha`` is ``None`` when the payload carried none (GitHub also sets it on an
    open PR, as its test merge; the reader uses it only when ``merged`` is true).
    """

    state: str  # ``open`` / ``closed``, lower-cased
    merged: bool
    head_sha: str
    base_ref: str
    merge_commit_sha: str | None


@dataclass(frozen=True)
class OpenPr:
    """One row of the open-PR listing (``GET /repos/{o}/{r}/pulls?state=open``).

    Only the listing's own fields. The listing carries no review, merge-state or body
    information, and this type deliberately has no field for any of them.
    """

    ref: PrRef
    draft: bool
    head_sha: str
    created_at: datetime


class OpenPrListingError(Exception):
    """The open-PR listing could not be read completely.

    ``outcome`` is one of ``http_error`` / ``timeout`` / ``auth_failure`` /
    ``parse_error`` -- the stall ledger's ``FetchOutcome`` values, spelled as strings so
    this module does not import the ledger at import time.
    """

    def __init__(self, message: str, *, outcome: str) -> None:
        super().__init__(message)
        self.outcome = outcome


@dataclass(frozen=True)
class PrHeadRow:
    """One PR whose head branch is a given name (``GET /repos/{o}/{r}/pulls?head=...``).

    Only what the git-sync hook's generation search reads (ADR-2026-10-09-23 D8, design v1.2
    B-2): ``merged_at`` is set exactly when the PR was merged, so a squash merge (which leaves
    no ancestry in git) is still seen as "this name is used".
    """

    number: int
    state: str
    merged_at: str | None


@dataclass(frozen=True)
class OpenPrListing:
    """A complete open-PR listing: the rows that parsed, and how many did not."""

    prs: tuple[OpenPr, ...]
    examined: int
    unrecognized: int


@dataclass(frozen=True)
class GatePr:
    """One open PR as 1c reads it: the listing's own fields, without a per-PR read.

    Separate from :class:`OpenPr`, whose contract is to carry no body or merge-state field.
    """

    ref: PrRef
    draft: bool
    head_sha: str
    base_ref: str
    body: str
    author_login: str
    author_type: str
    created_at: datetime
    #: The listing row's ``requested_reviewers`` logins (T-gate-fires-on-review-request §1). A
    #: team request (``requested_teams``) is not carried: it names no person who asked. A missing
    #: or malformed field reads as empty, i.e. "no request".
    requested_logins: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewRequestEvent:
    """One ``review_requested`` timeline event that names a user reviewer.

    The gate's review-request trigger (T-gate-fires-on-review-request §1) takes the newest one
    naming the gate's own login: its ``event_id`` is the request id the fire marker carries, and
    its actor is who asked. A re-request makes a new event, so a new id.
    """

    event_id: int
    requested_login: str
    actor_login: str
    actor_type: str
    created_at: datetime | None


@dataclass(frozen=True)
class IssueCommentInfo:
    """One issue comment on a PR (the subset the review-request notice de-duplication reads)."""

    body: str
    author_login: str
    created_at: datetime | None


class GateRequestReadError(Exception):
    """A read for the review-request trigger failed, already classified (design v1.1 §B).

    ``transient`` is a timeout, a transport error, a 5xx or a rate limit; anything else (a plain
    4xx, a body that is not JSON or not a list) is permanent. ``code`` is a short machine word
    (``transient`` / ``http-<status>`` / ``shape``) the caller turns into a notice reason.
    """

    def __init__(self, message: str, *, transient: bool, code: str) -> None:
        super().__init__(message)
        self.transient = transient
        self.code = code


@dataclass(frozen=True)
class GatePrListing:
    prs: tuple[GatePr, ...]
    examined: int
    unrecognized: int = 0


@dataclass(frozen=True)
class ReviewInfo:
    """A submitted PR review (the subset the naysayer debounce reads)."""

    login: str  # the reviewer's GitHub login (``user.login``)
    state: str  # APPROVED / CHANGES_REQUESTED / COMMENTED / DISMISSED / PENDING
    commit_id: str | None  # the head SHA the review was submitted against
    submitted_at: str | None
    # The review's own id. Added for the stall ledger (T-stalled-pr-has-no-detector msg-4685
    # §3): a review is a motion event, identified by this id. Defaulted so every existing
    # construction is unchanged.
    review_id: str | None = None
    # The review's raw body, as the reviews list already returns it (no extra call). Read by
    # B-(a) coverage to recover the diff fingerprint the gate stamped on a prior APPROVE
    # (T-gate-verdict-not-a-function-of-its-input msg-8424 D-2'). Defaulted like ``review_id``.
    body: str | None = None


# T-gate-verdict-not-a-function-of-its-input (msg-8810 D-2'' / msg-8812 Obj-3-2): every content
# review the gate posts carries this hidden line, so a later gate run can tell whether a prior
# APPROVE read the very same diff text. ``<hex>`` is ``sha256(view.text.encode("utf-8"))`` —
# the diff string handed to ``_build_messages``, i.e. after ``.naysayer-ignore`` filtering and
# truncation. Only the diff text is fingerprinted; the rest of the prompt (PR slug, B-(a)
# marker) is not. The name and ``v1`` identify that hash domain: any other name or version (the
# earlier raw-diff ``mindwire:diff-sha256`` included) is not comparable and parses as ``None``.
# The gate writes the line below the critique, so :func:`parse_reviewed_diff_sha256_marker`
# takes the LAST whole-line match: a marker the model quoted inside the critique sits above it
# and never wins (msg-8425 advisory 2).
REVIEWED_DIFF_SHA256_MARKER_PREFIX = "<!-- mindwire:reviewed-diff-sha256 v1 "
_REVIEWED_DIFF_SHA256_MARKER_RE = re.compile(
    r"^<!-- mindwire:reviewed-diff-sha256 v1 ([0-9a-f]{64}) -->$", re.MULTILINE
)


def reviewed_diff_sha256(reviewed_diff: str) -> str:
    """Fingerprint of the diff text the model read: sha256 over its UTF-8 bytes, hex."""
    return hashlib.sha256(reviewed_diff.encode("utf-8")).hexdigest()


def render_reviewed_diff_sha256_marker(digest: str) -> str:
    return f"{REVIEWED_DIFF_SHA256_MARKER_PREFIX}{digest} -->"


def parse_reviewed_diff_sha256_marker(body: str | None) -> str | None:
    """The ``v1`` reviewed-diff fingerprint in a review body, or ``None`` when there is none.

    The LAST whole-line ``v1`` match wins (the gate writes its line after the critique). A body
    without a ``v1`` marker returns ``None`` — "cannot compare", never a guess.
    """
    if not body:
        return None
    matches = _REVIEWED_DIFF_SHA256_MARKER_RE.findall(body)
    return matches[-1] if matches else None


@dataclass(frozen=True)
class CrossPrApproveCoverage:
    """A commit in this PR's diff already carries a head-bound APPROVE on another PR.

    B-(a) accountability marker (msg-473 §5 / msg-475 §5 / msg-478 §0): the driver
    stamps these onto the review-request body so the naysayer *sees* which commits
    were already adjudicated. It is a marker for ARCHIVE-side accountability
    (msg-473 §3 — "(a) は enforcement を買わない。accountability を買う"), NOT a
    procedural constraint on the verdict.

    ``sha`` is a commit sha that is BOTH (i) part of the reviewed PR's diff range
    AND (ii) the exact head sha that another PR's APPROVE was submitted against.
    ``other_pr`` is that other PR (never the reviewed PR itself). ``approved_at``
    is the ``submitted_at`` of the APPROVE, retained so a reader can order events.
    """

    sha: str
    other_pr: PrRef
    approved_at: str | None
    # The ``v1`` reviewed-diff fingerprints the gate stamped on EVERY qualifying APPROVE of
    # this (sha, other_pr) pair (msg-8812 Obj-3-2; PR-gate #556 round 1 obj 2), in review
    # order. A body without a ``v1`` marker (an older review, or another marker version)
    # contributes nothing. The coverage row stays one per pair, but no fingerprint is
    # dropped: an older unmarked or differing APPROVE must not hide a later matching one.
    # Only an exact match against this run's fingerprint licenses the "identical reviewed
    # diff" note; an empty tuple keeps the note silent.
    prior_diff_sha256s: tuple[str, ...] = ()


def _read_failure_label(exc: BaseException) -> str:
    """Public-safe label of a failed read: class name, plus the HTTP status when known.

    Never ``str(exc)`` — a ``GitHubHTTPError`` message carries paths and response detail and
    the label reaches a public PR notice (msg-8424 Obj-1-2, msg-8810 D-1').
    """
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    return f"{name} status={status}" if isinstance(status, int) else name


@dataclass(frozen=True)
class CoverageLookup:
    """What one B-(a) coverage lookup found, and which reads failed (msg-8810 D-1').

    ``coverage`` is the head-bound APPROVE rows that were found. ``read_failures`` holds one
    :func:`_read_failure_label` per read that failed (commits list, commit→pulls, reviews, or
    the outer belt) — labels only, never exception messages. The lookup stays fail-open: a
    failed read is recorded and skipped, never raised.

    ``state``: ``ok-empty`` (nothing found, nothing failed), ``ok`` (rows found; may be
    partial when reads also failed) or ``failed`` (nothing found and at least one read failed —
    "no coverage" cannot be told apart from "could not look").

    A 2xx commits, commit→pulls or reviews page whose body is not a JSON list counts as a
    failed read (:meth:`GitHubClient._get_rows_strict`). The reviews read uses the
    coverage-only :meth:`GitHubClient._list_pr_reviews_strict` (PR-gate #556 round 2); the
    shared :meth:`GitHubClient.fetch_pr_reviews_strict`, which has other strict callers, is
    left unchanged.
    """

    coverage: list[CrossPrApproveCoverage] = field(default_factory=list)
    read_failures: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        if self.coverage:
            return "ok"
        return "failed" if self.read_failures else "ok-empty"


#: GraphQL ``MergeableState`` -> :func:`gate_admission`'s ``head_conflicting``. ``UNKNOWN`` and
#: any value GitHub adds later are absent, so they read as ``None`` ("not known yet"), which is
#: the value admission treats with the most caution (R1e / R1f), never as "mergeable".
_MERGEABLE_TO_CONFLICTING: dict[str, bool] = {"CONFLICTING": True, "MERGEABLE": False}


@dataclass(frozen=True)
class HeadSummary:
    """The PR head as the stall-ledger needs it: which commit, when, and whether CI concluded.

    Read by :meth:`GitHubClient.fetch_head_summary`, which -- unlike
    :meth:`GitHubClient.fetch_check_rollup` -- never asks for the per-check ``contexts``. A
    fine-grained PAT is refused those on private repositories (the GraphQL answer is partial
    data plus a ``FORBIDDEN`` error), so a read that needs them can never see a private repo's
    PRs. ``rollup_state`` is ``statusCheckRollup.state`` (``SUCCESS`` / ``FAILURE`` / ``ERROR`` /
    ``PENDING`` / ``EXPECTED``), or ``None`` when the head has no checks at all.
    """

    head_sha: str
    head_committed_date: datetime
    rollup_state: str | None


@dataclass(frozen=True)
class CheckRollup:
    """The facts :func:`~spirrow_mindwire.gate_admission.gate_admission` needs about a head.

    Constructed **only when the read succeeded**, which is the whole point of the type.
    :func:`gate_admission`'s ``rollup`` parameter documents that "the caller must not conflate
    'empty' with 'not yet fetched' — a failed fetch should be raised at the caller, not passed in
    as empty", because an unread rollup passed in as ``[]`` would be judged by R1a / R1b (a
    CheckSuite-startup race, or "no CI configured") instead of by the caller's own error policy.
    :meth:`GitHubClient.fetch_check_rollup` therefore returns ``None`` on every failure and a
    ``CheckRollup`` only on success, so an empty ``rows`` is always a *measured* empty.

    ``head_pushed_at`` is the best available proxy for "when this SHA first appeared at head",
    per :func:`gate_admission`'s documented preference order. See
    :meth:`GitHubClient.fetch_check_rollup` for which element of that order this build actually
    gets, and the measurement behind it.

    ``head_conflicting`` is GitHub's ``PullRequest.mergeable`` mapped onto
    :func:`gate_admission`'s parameter of the same name: ``CONFLICTING`` -> ``True``,
    ``MERGEABLE`` -> ``False``, ``UNKNOWN`` (or anything unrecognised) -> ``None``.
    ``base_sha`` is ``PullRequest.baseRefOid`` — the base the mergeability was computed
    against, which keys the mergeable-unknown record (T-ci-wait-misreads-conflicting-pr-as-no-ci
    v0.5); ``""`` when GitHub did not answer it. Neither has a default, for the same reason the
    admission parameters have none: a constructor that forgot them must not silently read as
    "mergeable".
    """

    head_sha: str
    head_committed_date: datetime
    head_pushed_at: datetime
    rows: tuple[CheckRow, ...]
    head_conflicting: bool | None
    base_sha: str


#: GraphQL ``CheckStatusState`` / ``StatusState`` are SCREAMING_CASE while
#: :mod:`~spirrow_mindwire.gate_admission` compares against lowercase
#: (:data:`~spirrow_mindwire.gate_admission.COMPLETED`,
#: :data:`~spirrow_mindwire.gate_admission.RED_CONCLUSIONS`). Normalising by ``.lower()`` rather
#: than by a lookup table is deliberate: every red conclusion GitHub can emit
#: (``FAILURE`` / ``TIMED_OUT`` / ``CANCELLED`` / ``ACTION_REQUIRED`` / ``STARTUP_FAILURE``)
#: lowercases exactly onto a member of ``RED_CONCLUSIONS``, and a conclusion GitHub adds later
#: lowercases onto a string that is simply not in that frozenset — i.e. it reads as *not red*,
#: which matches ``_red``'s own treatment of an unknown conclusion. A table would have to be
#: edited to stay correct; this cannot drift.
#:
#: ``StatusContext`` (the legacy commit-status variant) has no status/conclusion pair at all,
#: only a ``state``. These two maps project it onto the pair so one :class:`CheckRow` shape
#: covers both variants, exactly as :class:`CheckRow`'s docstring says the caller must.
_STATUS_CONTEXT_STATUS: dict[str, str] = {
    "SUCCESS": "completed",
    "FAILURE": "completed",
    "ERROR": "completed",
    "PENDING": "pending",
    "EXPECTED": "pending",
}
_STATUS_CONTEXT_CONCLUSION: dict[str, str | None] = {
    "SUCCESS": "success",
    "FAILURE": "failure",
    # GitHub's ``ERROR`` is a hard failure of the reporting integration, not a soft warning;
    # ``_GRAPHQL_ROLLUP_STATES`` above already folds it into FAILURE for the aggregate read and
    # this keeps the per-row view consistent with it.
    "ERROR": "failure",
    "PENDING": None,
    "EXPECTED": None,
}


# Run conclusions that count as "not a failure" (ADR-16 §D-4 state mapping).
_CI_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


def _required_workflows_from_env() -> frozenset[str] | None:
    """The naysayer's CI gate scope, from ``MINDWIRE_NAYSAYER_REQUIRED_WORKFLOWS``.

    A comma-separated list of GitHub Actions workflow ``name``s that constitute
    the gate (e.g. ``voxel-gate``). When set, only those workflows decide the CI
    state — advisory / warning-only workflows (a drift job that queues forever on
    an unavailable self-hosted runner) can no longer hold the gate PENDING. When
    unset (the default), every workflow counts, preserving the prior behavior.
    Empty / whitespace-only → ``None`` (all workflows).
    """
    raw = os.environ.get("MINDWIRE_NAYSAYER_REQUIRED_WORKFLOWS", "").strip()
    if not raw:
        return None
    names = frozenset(s.strip() for s in raw.split(",") if s.strip())
    return names or None


def _derive_ci_state(
    workflow_runs: list[Any],
    head_sha: str,
    required_workflows: frozenset[str] | None = None,
) -> CiStatus:
    """Aggregate GitHub Actions ``workflow_runs`` into a :class:`CiStatus`.

    When ``required_workflows`` is non-empty, only runs whose ``name`` is in that
    set are considered (advisory / non-gating workflows are ignored).

    Then dedupe to the latest run per ``workflow_id`` (so a re-run / superseded
    older run doesn't false-fail): any non-``completed`` → PENDING; any completed
    run whose ``conclusion`` is not success/neutral/skipped → FAILURE; all
    success → SUCCESS.

    ``required_workflows`` is a *checklist*, not just an allowlist: SUCCESS also
    requires that every name in the set has produced a run for this SHA. A required
    workflow GitHub Actions has not created a run for yet (delayed scheduling, a
    matrix not yet expanded) holds the gate PENDING — otherwise the subset that did
    run could open the gate while a required workflow is still missing. With a
    checklist an absent required run is *always* a wait state (PENDING), whether
    NONE have been scheduled yet or only SOME — one reality, one state — never
    UNKNOWN. UNKNOWN is reserved for the no-checklist case where the SHA has no CI
    runs at all (plus read/parse failures upstream): the genuine "is there even CI
    for this SHA?" fail-closed value, never SUCCESS.
    """
    latest: dict[Any, dict[str, Any]] = {}
    for run in workflow_runs:
        if not isinstance(run, dict):
            continue
        if required_workflows and str(run.get("name") or "") not in required_workflows:
            continue  # advisory / non-gating workflow: does not decide the gate
        wid = run.get("workflow_id")
        prev = latest.get(wid)
        if prev is None or int(run.get("run_number") or 0) >= int(prev.get("run_number") or 0):
            latest[wid] = run
    runs = list(latest.values())
    if not runs:
        # No considered runs. With a checklist this is the same "a required run
        # hasn't been scheduled yet" wait as the partial-coverage case below →
        # PENDING, not UNKNOWN (UNKNOWN's gate message misreports a token/permissions
        # problem). Without a checklist, zero runs is the genuine "is there any CI
        # for this SHA?" fail-closed UNKNOWN. (naysayer PR #111 round 2: don't split
        # one reality across UNKNOWN/PENDING by Actions' scheduling timeline.)
        if required_workflows:
            return CiStatus(state=CiState.PENDING, head_sha=head_sha, failing=[])
        return CiStatus(state=CiState.UNKNOWN, head_sha=head_sha, failing=[])
    if any(run.get("status") != "completed" for run in runs):
        return CiStatus(state=CiState.PENDING, head_sha=head_sha, failing=[])
    failing = [
        str(run.get("name") or run.get("workflow_id"))
        for run in runs
        if run.get("conclusion") not in _CI_OK_CONCLUSIONS
    ]
    if failing:
        return CiStatus(state=CiState.FAILURE, head_sha=head_sha, failing=failing)
    # Coverage check: with an explicit required-workflows checklist, every required
    # workflow must have produced a run for this SHA before the gate can open. A
    # required run GitHub Actions hasn't created yet would otherwise let the subset
    # that did run open the gate — so a missing required workflow holds it PENDING
    # (fail-closed), never SUCCESS. (naysayer PR #111: "required" is a checklist,
    # not just an allowlist filter on the runs that happen to be present.)
    if required_workflows:
        present = {str(run.get("name") or "") for run in runs}
        if not required_workflows <= present:
            return CiStatus(state=CiState.PENDING, head_sha=head_sha, failing=[])
    return CiStatus(state=CiState.SUCCESS, head_sha=head_sha, failing=[])


def parse_pr_ref(text: str) -> PrRef | None:
    """Extract a :class:`PrRef` from free text (PR URL or ``owner/repo#n``).

    Returns ``None`` if no PR reference is present (the caller decides whether
    that is a no-op or an error).
    """
    m = _PR_URL_RE.search(text)
    if m is None:
        m = _PR_SHORT_RE.search(text)
    if m is None:
        return None
    return PrRef(owner=m.group(1), repo=m.group(2), number=int(m.group(3)))


class GitHubError(Exception):
    """Base class for all GitHub client errors."""


class GitHubHTTPError(GitHubError):
    """HTTP-layer failure: network error, non-2xx status, or malformed body.

    Fail-loud (ADR-07 §2.6): a failed fetch/submit surfaces here rather than
    degrading silently, so the naysayer adapter can fail-closed halt.

    ``retry_after`` and ``rate_limited`` carry the header-derived hints the
    classifier (:func:`classify_http_error`, T-gate-review-submit-failure-handling
    D-1) needs to tell secondary-rate-limit 403s apart from permission 403s: a
    403 with ``Retry-After`` or exhausted ``x-ratelimit-remaining`` is
    retryable, a plain 403 is not. Both default to their neutral values
    (``None`` / ``False``) so the many call sites that construct this without
    header context stay unchanged; the writer wraps that populate them are
    added at the submit path.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.rate_limited = rate_limited


@dataclass(frozen=True)
class PrRoutingFacts:
    """What the naysayer tier routing reads off one PR (ADR-14 §7.3).

    ``changed_files`` is GitHub's own count of the PR's changed files. The routing compares
    it with the number of entries the files endpoint actually listed, so an incomplete list
    is detected rather than assumed complete (msg-6573 (b)).
    """

    base_ref: str
    head_sha: str
    labels: frozenset[str]
    changed_files: int


# GitHub's ``GET /pulls/{n}/files`` returns at most this many files in total, however it is
# paginated (REST docs: "Responses include a maximum of 3000 files"). Reaching it means the
# list may be cut off.
PR_FILES_LIST_CAP = 3000


@dataclass(frozen=True)
class PrFileList:
    """The paths ``GET /pulls/{n}/files`` named, and how many file entries it returned.

    ``paths`` holds every ``filename`` AND every ``previous_filename``, whatever the entry's
    ``status`` (``renamed`` or ``copied``): a file renamed or copied OUT of a protected glob
    still carries protected content (msg-6579, Einstein's advisory on the next message).
    """

    paths: tuple[str, ...]
    entries: int


# ``GET /compare/{base}...{head}`` lists at most this many changed files (REST docs: "the
# response will include a comparison of up to 300 files"). Reaching it means the list may be cut.
COMPARE_FILES_CAP = 300

# :meth:`GitHubClient.list_issue_bodies` reads at most this many pages of 100 and raises past it.
ISSUE_LIST_PAGE_LIMIT = 50


@dataclass(frozen=True)
class CompareFacts:
    """What one three-dot compare says about ``base...head``, beyond its diff text.

    ``merge_base_sha`` is the commit the three-dot diff is taken from. ``paths`` holds every
    ``filename`` and ``previous_filename`` of the listed files. ``complete`` is ``False`` when the
    listing reached :data:`COMPARE_FILES_CAP`, so a caller never takes a cut list for the whole.
    """

    status: str
    merge_base_sha: str
    paths: tuple[str, ...]
    complete: bool


class PrHeadListingShapeError(GitHubError):
    """The head-filtered PR listing answered 2xx with a body this client cannot read.

    Kept apart from :class:`GitHubHTTPError` on purpose: :func:`classify_http_error` reads a
    ``status_code`` of ``None`` as a transport fault (retryable), and a malformed body is the
    opposite — the same request will produce it again (design v1.2: レスポンス形式の不一致 =
    恒久的なエラー).
    """


class GitHubReviewClient(Protocol):
    """Structural view of the GitHub methods the naysayer adapter drives."""

    async def fetch_pr_diff(self, pr: PrRef) -> str: ...

    async def fetch_pr_base_and_head(self, pr: PrRef) -> tuple[str, str]: ...

    async def fetch_compare_diff(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> str: ...

    async def fetch_compare_status(
        self, owner: str, repo: str, base_sha: str, head_sha: str
    ) -> str: ...

    async def fetch_compare_facts(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> CompareFacts: ...

    async def list_issue_bodies(
        self, owner: str, repo: str, *, creator: str
    ) -> list[tuple[int, str]]: ...

    async def create_issue(
        self, owner: str, repo: str, *, title: str, body: str, labels: tuple[str, ...] = ()
    ) -> int: ...

    async def list_issue_comments(self, pr: PrRef) -> list[IssueCommentInfo]: ...

    async def post_issue_comment(self, pr: PrRef, body: str) -> None: ...

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus: ...

    async def fetch_pr_reviews(self, pr: PrRef) -> list[ReviewInfo]: ...

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]: ...

    async def submit_review(
        self, pr: PrRef, *, event: ReviewEvent, body: str, commit_id: str | None = None
    ) -> dict[str, Any]: ...

    async def probe_identity(self) -> int: ...

    async def find_cross_pr_head_bound_approves(
        self, pr: PrRef, *, reviewer_login: str
    ) -> CoverageLookup: ...

    async def fetch_file_at(self, pr: PrRef, *, path: str, ref: str) -> str | None: ...

    async def fetch_pr_routing_facts(self, pr: PrRef) -> PrRoutingFacts: ...

    async def fetch_pr_files(self, pr: PrRef) -> PrFileList: ...

    async def fetch_pr_state(self, pr: PrRef) -> PrState: ...

    async def aclose(self) -> None: ...


def _review_infos_from_rows(rows: list[Any]) -> list[ReviewInfo]:
    """Decode one page of ``GET /pulls/{n}/reviews`` rows into :class:`ReviewInfo`.

    Pure row decoder shared by every reviews reader (fail-soft, strict, coverage-strict),
    so the field mapping lives in one place while each reader keeps its own HTTP failure
    contract (DESIGN v3 §3). Non-dict rows are skipped.
    """
    out: list[ReviewInfo] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        user = row.get("user")
        login = str(user.get("login") or "") if isinstance(user, dict) else ""
        cid = row.get("commit_id")
        submitted = row.get("submitted_at")
        rid = row.get("id")
        body = row.get("body")
        out.append(
            ReviewInfo(
                login=login,
                state=str(row.get("state") or ""),
                commit_id=str(cid) if cid else None,
                submitted_at=str(submitted) if submitted else None,
                review_id=str(rid) if rid is not None else None,
                body=body if isinstance(body, str) else None,
            )
        )
    return out


class GitHubClient:
    """Thin async client over the GitHub REST API (diff fetch + review submit).

    A single instance is **shared** across naysayer sessions (one httpx pool)
    and closed once at adapter teardown via :meth:`aclose`.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = _DEFAULT_API_BASE,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token if token is not None else github_token()
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout_seconds,
            headers=headers,
            transport=transport,
        )

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch_pr_diff(self, pr: PrRef) -> str:
        """PR diff via a three-dot ``compare`` — the same view a human sees on GitHub.

        Two reads (fail-loud on either):

        1. ``GET /repos/{owner}/{repo}/pulls/{n}`` (JSON) — learn the PR's ``base.ref``
           (branch name, resolved fresh each call) and ``head.sha`` (the specific
           commit we then compare against).
        2. ``GET /repos/{owner}/{repo}/compare/{base_ref}...{head_sha}`` with
           ``Accept: application/vnd.github.v3.diff`` — the three-dot form asks
           GitHub for the diff from the **merge base** of ``base_ref`` and
           ``head_sha`` to ``head_sha``.

        Why not ``GET /pulls/{n}`` in diff form (the endpoint this method used
        to hit): that endpoint diffs against the ``base.sha`` snapshotted **at PR
        creation time**, not the current base head. If the base moved forward
        with commits that are also ancestors of ``head_sha`` (a stacked PR whose
        parent has landed; a branch that pulled ``develop`` in; the empty-merge
        workaround that this fix retires), the returned diff carries all the
        already-merged code as if it belonged to this PR. A measured example
        (``SpirrowGames/spirrow-lexora#10``, 2026-08-31): the pulls/{n} diff
        was 183,288 chars; the true PR was 86,585 — the 53% excess was PR #9,
        which the same gate had already APPROVED and merged. The gate would
        then object to code that no longer belongs to the PR it is reviewing,
        and any cap on the diff would fire on the union rather than the PR
        itself. See ``spec/design/T-gate-reads-stale-base-diff.md`` for the
        end-to-end reasoning; the short of it is that ``compare`` computes
        against the current merge base, so already-landed ancestors drop out.

        Both reads raise :class:`GitHubHTTPError` on failure (no fallback to the
        old endpoint): the old failure mode was **silent** (a wrong-but-parseable
        diff), which is exactly what fail-loud is meant to preclude. An
        unreachable / non-2xx response is loud, and that is the trade.
        """
        base_ref, head_sha = await self.fetch_pr_base_and_head(pr)
        return await self.fetch_compare_diff(pr.owner, pr.repo, base_ref, head_sha)

    async def fetch_pr_base_and_head(self, pr: PrRef) -> tuple[str, str]:
        """Step 1 of :meth:`fetch_pr_diff`: the PR's ``(base.ref, head.sha)``, fail-loud.

        Split out (T-fix-now-vs-followup-is-mechanical, Bohr msg-5239 §1) so a caller that
        already knows the head it means — ``mindwire pr-diff-size`` right after a push, when
        this metadata's ``head.sha`` may still lag — can take ``base.ref`` from here and pass
        its own head to :meth:`fetch_compare_diff`. The gate still reads both from here.
        """
        # Same JSON we already read on the CI path (see :meth:`_fetch_ci_status_rest`).
        meta_path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
        try:
            resp = await self._client.get(meta_path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {meta_path} (pr meta): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {meta_path} (pr meta) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            payload = resp.json()
            base_ref = str(payload["base"]["ref"])
            head_sha = str(payload["head"]["sha"])
        except (ValueError, KeyError, TypeError) as exc:
            raise GitHubHTTPError(f"GET {meta_path} (pr meta): malformed response: {exc}") from exc
        if not base_ref or not head_sha:
            raise GitHubHTTPError(f"GET {meta_path} (pr meta): missing base.ref or head.sha")
        return base_ref, head_sha

    async def fetch_pr_routing_facts(self, pr: PrRef) -> PrRoutingFacts:
        """``GET /repos/{owner}/{repo}/pulls/{n}`` → base ref, head sha and label names, fail-loud.

        Feeds the naysayer tier routing (ADR-14 §7.3). The caller treats ANY failure here as
        "could not read" and routes to the Gemini tier, so this raises rather than guessing an
        empty label set — an empty set would read as "no ``n3-sensitive`` marker".
        """
        meta_path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
        try:
            resp = await self._client.get(meta_path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {meta_path} (routing facts): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {meta_path} (routing facts) returned {resp.status_code}: "
                f"{_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            payload = resp.json()
            base_ref = str(payload["base"]["ref"])
            head_sha = str(payload["head"]["sha"])
            labels = frozenset(str(label["name"]) for label in payload["labels"])
            changed_files = payload["changed_files"]
        except (ValueError, KeyError, TypeError) as exc:
            raise GitHubHTTPError(
                f"GET {meta_path} (routing facts): malformed response: {exc}"
            ) from exc
        if not base_ref or not head_sha:
            raise GitHubHTTPError(f"GET {meta_path} (routing facts): missing base.ref or head.sha")
        if isinstance(changed_files, bool) or not isinstance(changed_files, int):
            raise GitHubHTTPError(f"GET {meta_path} (routing facts): no integer changed_files")
        return PrRoutingFacts(
            base_ref=base_ref, head_sha=head_sha, labels=labels, changed_files=changed_files
        )

    async def fetch_pr_files(self, pr: PrRef) -> PrFileList:
        """``GET /repos/{owner}/{repo}/pulls/{n}/files`` (paginated), fail-loud.

        Feeds the naysayer tier routing (ADR-14 §7.3). The caller routes to Gemini on any
        failure, and also when ``entries`` differs from the PR's ``changed_files`` or reaches
        :data:`PR_FILES_LIST_CAP`, so this never has to guess at completeness itself.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/files"
        paths: list[str] = []
        entries = 0
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                raise GitHubHTTPError(f"GET {path} (pr files): {exc}") from exc
            if resp.status_code >= 400:
                raise GitHubHTTPError(
                    f"GET {path} (pr files) returned {resp.status_code}: {_error_detail(resp)}",
                    status_code=resp.status_code,
                )
            try:
                rows = resp.json()
            except ValueError as exc:
                raise GitHubHTTPError(f"GET {path} (pr files): malformed JSON: {exc}") from exc
            if not isinstance(rows, list):
                raise GitHubHTTPError(f"GET {path} (pr files): not a list")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("filename"), str):
                    raise GitHubHTTPError(f"GET {path} (pr files): entry without filename")
                entries += 1
                for key in ("filename", "previous_filename"):
                    value = row.get(key)
                    if isinstance(value, str) and value and value not in paths:
                        paths.append(value)
            if len(rows) < 100 or entries >= PR_FILES_LIST_CAP:
                break
            page += 1
        return PrFileList(paths=tuple(paths), entries=entries)

    async def fetch_default_branch(self, owner: str, repo: str) -> str:
        """``GET /repos/{owner}/{repo}`` → ``default_branch``, fail-loud (design-time trusted)."""
        path = f"/repos/{owner}/{repo}"
        try:
            resp = await self._client.get(path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path} (default branch): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} (default branch) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            branch = resp.json()["default_branch"]
        except (ValueError, KeyError, TypeError) as exc:
            raise GitHubHTTPError(f"GET {path} (default branch): malformed: {exc}") from exc
        if not isinstance(branch, str) or not branch:
            raise GitHubHTTPError(f"GET {path} (default branch): empty default_branch")
        return branch

    async def fetch_pr_head_sha_strict(self, pr: PrRef) -> str:
        """The PR's ``head.sha`` from REST ``GET /pulls/{n}``; raises :class:`GitHubHTTPError`.

        The gate resume's head read for a REQUEST_CHANGES relay
        (:class:`~spirrow_mindwire.conductor.gate_resume.PrHeadSource`;
        T-gate-resume-private-repo-pat-forbidden-stalls, Bohr msg-7563 修正 1). It replaces the
        GraphQL rollup there because a fine-grained PAT is refused ``statusCheckRollup.contexts``
        on a private repo, while this endpoint is the one the gate already reads for its diff.
        Like :meth:`fetch_pr_base_and_head`, ``head.sha`` can lag a push by a moment.
        """
        _, head_sha = await self.fetch_pr_base_and_head(pr)
        return head_sha

    async def fetch_pr_merge_facts_strict(self, pr: PrRef) -> PrMergeFacts:
        """REST ``GET /pulls/{n}`` → :class:`PrMergeFacts`; raises :class:`GitHubHTTPError`.

        The gate resume's read for a MERGE relay (T-guard-i-blocks-post-merge-readonly-checks):
        state, merged, head, base and merge commit from one answer, so the five cannot come from
        two different moments of the PR. REST, not the GraphQL rollup, for the reason
        :meth:`fetch_pr_head_sha_strict` gives. Fail-loud on transport, non-2xx, a malformed body,
        an empty ``head.sha`` / ``base.ref`` and a ``state`` other than ``open`` / ``closed``.
        """
        meta_path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
        try:
            resp = await self._client.get(meta_path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {meta_path} (merge facts): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {meta_path} (merge facts) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
            )
        try:
            payload = resp.json()
            state = str(payload["state"]).lower()
            merged = payload.get("merged")
            # Raw values, not ``str(...)``: ``str(None)`` is the nonempty ``"None"``, which
            # would let a null ``head.sha`` / ``base.ref`` through as a fact (PR #672 gate
            # round 1). Pinned by
            # tests/test_gate_resume_merge.py::test_merge_facts_reader_rejects_null_head_or_base.
            head_sha = payload["head"]["sha"]
            base_ref = payload["base"]["ref"]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise GitHubHTTPError(f"GET {meta_path} (merge facts): malformed: {exc}") from exc
        if state not in ("open", "closed") or not isinstance(merged, bool):
            raise GitHubHTTPError(
                f"GET {meta_path} (merge facts): state={state!r} merged={merged!r}"
            )
        if (
            not isinstance(head_sha, str)
            or not head_sha
            or not isinstance(base_ref, str)
            or not base_ref
        ):
            raise GitHubHTTPError(f"GET {meta_path} (merge facts): missing base.ref or head.sha")
        raw_merge = payload.get("merge_commit_sha")
        return PrMergeFacts(
            state=state,
            merged=merged,
            head_sha=head_sha,
            base_ref=base_ref,
            merge_commit_sha=raw_merge if isinstance(raw_merge, str) and raw_merge else None,
        )

    async def fetch_compare_diff(self, owner: str, repo: str, base_ref: str, head_sha: str) -> str:
        """Step 2 of :meth:`fetch_pr_diff`: the three-dot ``compare`` diff, fail-loud.

        This is the exact artifact the PR gate measures (``len()`` of this text is the gate's
        ``DiffView.original_chars``). A head SHA GitHub does not know (not yet pushed) is a
        non-2xx here and raises :class:`GitHubHTTPError` — never an empty diff.
        """
        # `base_ref` is URL-encoded because a feature-branch name may contain `/` (e.g.
        # `feature/stacked`); leaving a raw slash in the path segment routes to a different
        # endpoint and returns 404. Head is a hex SHA and needs no encoding, but the same
        # `quote` call is harmless on it.
        base_seg = quote(base_ref, safe="")
        head_seg = quote(head_sha, safe="")
        compare_path = f"/repos/{owner}/{repo}/compare/{base_seg}...{head_seg}"
        try:
            resp = await self._client.get(
                compare_path, headers={"Accept": "application/vnd.github.v3.diff"}
            )
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {compare_path} (diff): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {compare_path} (diff) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        diff = resp.text
        # D-8: log the compare parameters and resulting size so a reader can
        # cross-check the input the gate is about to judge. Not a body field —
        # the review body format is fixed by other tests and this log is
        # deliberately out-of-band.
        logger.info(
            "fetch_pr_diff: compare %s...%s -> %d chars",
            base_ref,
            head_sha[:12],
            len(diff),
        )
        return diff

    async def fetch_compare_status(
        self, owner: str, repo: str, base_sha: str, head_sha: str
    ) -> str:
        """GitHub's ``status`` of ``base...head``: ahead / identical / behind / diverged.

        ``base`` is an ancestor of ``head`` exactly when this is ``ahead`` or ``identical``. Raises
        :class:`GitHubHTTPError` on a non-2xx or a body without a string ``status``; the caller
        decides what an unanswered ancestry question means.
        """
        base_seg, head_seg = quote(base_sha, safe=""), quote(head_sha, safe="")
        path = f"/repos/{owner}/{repo}/compare/{base_seg}...{head_seg}"
        try:
            resp = await self._client.get(path, params={"per_page": 1})
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            status = resp.json().get("status")
        except (ValueError, AttributeError) as exc:
            raise GitHubHTTPError(f"GET {path}: unreadable body: {exc}") from exc
        if not isinstance(status, str):
            raise GitHubHTTPError(f"GET {path}: no status in the response")
        return status

    async def fetch_compare_facts(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> CompareFacts:
        """``GET /compare/{base}...{head}`` as JSON: status, merge base and changed paths.

        Fail-loud like :meth:`fetch_compare_status`: a non-2xx, or a body without a string
        ``status`` / ``merge_base_commit.sha``, raises :class:`GitHubHTTPError`. ``base_ref`` is
        encoded the same way :meth:`fetch_compare_diff` encodes it (a branch name may hold ``/``).
        """
        base_seg, head_seg = quote(base_ref, safe=""), quote(head_sha, safe="")
        path = f"/repos/{owner}/{repo}/compare/{base_seg}...{head_seg}"
        try:
            resp = await self._client.get(path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise GitHubHTTPError(f"GET {path}: unreadable body: {exc}") from exc
        if not isinstance(data, dict):
            raise GitHubHTTPError(f"GET {path}: body is not an object")
        status = data.get("status")
        base_commit = data.get("merge_base_commit")
        merge_base = base_commit.get("sha") if isinstance(base_commit, dict) else None
        files = data.get("files")
        if not isinstance(status, str) or not isinstance(merge_base, str) or not merge_base:
            raise GitHubHTTPError(f"GET {path}: no status / merge_base_commit in the response")
        rows = files if isinstance(files, list) else []
        paths: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("filename", "previous_filename"):
                value = row.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
        return CompareFacts(
            status=status,
            merge_base_sha=merge_base,
            paths=tuple(dict.fromkeys(paths)),
            complete=isinstance(files, list) and len(rows) < COMPARE_FILES_CAP,
        )

    async def list_issue_bodies(
        self, owner: str, repo: str, *, creator: str
    ) -> list[tuple[int, str]]:
        """``(number, body)`` of every issue (any state) ``creator`` opened in the repo, fail-loud.

        Pull requests are left out. Every page is read: the out-of-scope issue filer decides
        "not filed yet" from this list, so a list cut short would file duplicates (PR #651 gate
        round 1, Obj 3). Past :data:`ISSUE_LIST_PAGE_LIMIT` pages this raises instead of
        returning a partial list, and the filer then files nothing.
        """
        path = f"/repos/{owner}/{repo}/issues"
        bodies: list[tuple[int, str]] = []
        for page in range(1, ISSUE_LIST_PAGE_LIMIT + 2):
            if page > ISSUE_LIST_PAGE_LIMIT:
                raise GitHubHTTPError(
                    f"GET {path}: more than {ISSUE_LIST_PAGE_LIMIT} pages of issues by "
                    f"{creator}; the list would be partial"
                )
            params: dict[str, str | int] = {
                "state": "all",
                "creator": creator,
                "per_page": 100,
                "page": page,
            }
            try:
                resp = await self._client.get(path, params=params)
            except httpx.RequestError as exc:
                raise GitHubHTTPError(f"GET {path}: {exc}") from exc
            if resp.status_code >= 400:
                raise GitHubHTTPError(
                    f"GET {path} returned {resp.status_code}: {_error_detail(resp)}",
                    status_code=resp.status_code,
                )
            try:
                rows = resp.json()
            except ValueError as exc:
                raise GitHubHTTPError(f"GET {path}: unreadable body: {exc}") from exc
            if not isinstance(rows, list):
                raise GitHubHTTPError(f"GET {path}: body is not a list")
            for row in rows:
                if isinstance(row, dict) and "pull_request" not in row:
                    number, body = row.get("number"), row.get("body")
                    if isinstance(number, int):
                        bodies.append((number, body if isinstance(body, str) else ""))
            if len(rows) < 100:
                break
        return bodies

    async def create_issue(
        self, owner: str, repo: str, *, title: str, body: str, labels: tuple[str, ...] = ()
    ) -> int:
        """``POST /repos/{owner}/{repo}/issues`` once; the new issue's number. Fail-loud."""
        path = f"/repos/{owner}/{repo}/issues"
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        try:
            resp = await self._client.post(path, json=payload)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"POST {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"POST {path} returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            number = resp.json().get("number")
        except (ValueError, AttributeError) as exc:
            raise GitHubHTTPError(f"POST {path}: unreadable body: {exc}") from exc
        if not isinstance(number, int):
            raise GitHubHTTPError(f"POST {path}: no issue number in the response")
        return number

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus:
        """Aggregate CI state for the PR head SHA — REST first, GraphQL as fallback.

        The REST path (:meth:`_fetch_ci_status_rest`) stays primary: it is the only
        one that can name the *failing* runs, which the REQUEST_CHANGES body cites.
        The GraphQL rollup is tried only when REST cannot answer (UNKNOWN).

        **Why a fallback exists at all.** Measured 2026-08-17 on
        ``SpirrowGames/spirrow-mindwire`` (private): ``GET /actions/runs`` returns
        403 for the review PAT and 404 for a classic ``repo``-scope token, while on
        the *same* repo with the *same* tokens ``GET /actions/workflows`` (identical
        ``actions=read``) and ``GET /contents/{path}`` both return 200. Two tokens
        with different grants failing on the same endpoint set is not a permission
        gap — the grants are demonstrably live — so widening the review identity
        does not fix it. GraphQL's ``statusCheckRollup`` answers for the same head
        SHA with the same token.

        Fail-closed either way (ADR-16 D-1): if both paths are unusable the state
        stays UNKNOWN and the naysayer withholds APPROVE.
        """
        rest = await self._fetch_ci_status_rest(pr)
        if rest.state is not CiState.UNKNOWN:
            return rest
        graph = await self._fetch_ci_status_graphql(pr)
        # Equally UNKNOWN: keep REST's, which may carry a head_sha GraphQL missed.
        return rest if graph.state is CiState.UNKNOWN else graph

    async def _fetch_ci_status_graphql(self, pr: PrRef) -> CiStatus:
        """``statusCheckRollup`` for the PR's head commit (the fallback path).

        Requests **only** the rollup ``state`` and the head SHA. The per-check
        ``contexts`` are omitted rather than requested-and-ignored: asking for them
        returns partial data plus a ``FORBIDDEN`` error entry on exactly the private
        repos this fallback exists for, and a half-error response is a worse thing
        to parse than one that never asked.

        The cost is real and stated: this path cannot name the failing checks, so
        :attr:`CiStatus.failing` is always empty here and a FAILURE body says "one
        or more checks" instead of listing them. The verdict is unaffected.
        """
        query = (
            "query($owner:String!,$name:String!,$number:Int!){"
            "repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){headRefOid "
            "commits(last:1){nodes{commit{statusCheckRollup{state}}}}}}}"
        )
        variables: dict[str, Any] = {"owner": pr.owner, "name": pr.repo, "number": pr.number}
        try:
            resp = await self._client.post(
                "/graphql", json={"query": query, "variables": variables}
            )
        except httpx.RequestError as exc:
            logger.warning("fetch_ci_status(graphql): %s (fail-closed UNKNOWN)", exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])
        if resp.status_code >= 400:
            logger.warning(
                "fetch_ci_status(graphql): -> %s (fail-closed UNKNOWN)", resp.status_code
            )
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])
        try:
            pull = resp.json()["data"]["repository"]["pullRequest"]
            head_sha = pull["headRefOid"]
            nodes = pull["commits"]["nodes"]
            rollup = nodes[0]["commit"]["statusCheckRollup"] if nodes else None
            state = rollup["state"] if rollup else None
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            logger.warning("fetch_ci_status(graphql): cannot parse: %s (fail-closed)", exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])
        # A PR with no checks has a null rollup — "cannot confirm green", the same
        # answer the REST path gives for a head SHA with no runs.
        return CiStatus(
            state=_GRAPHQL_ROLLUP_STATES.get(str(state), CiState.UNKNOWN),
            head_sha=str(head_sha) if head_sha else None,
            failing=[],
        )

    async def _fetch_ci_status_rest(self, pr: PrRef) -> CiStatus:
        """Aggregate the PR head SHA's GitHub Actions CI state (ADR-16 L1 / §D-4).

        Two reads: ``GET /pulls/{n}`` for the head SHA, then
        ``GET /actions/runs?head_sha={sha}`` for the workflow runs. **Fail-closed**
        (ADR-16 D-1): any 403 / network / parse failure → :attr:`CiState.UNKNOWN`
        (the naysayer never treats UNKNOWN as green), rather than raising — a CI
        read failure must not crash the review, it must withhold APPROVE.

        Uses the **Actions API** (not check-runs / Combined Status): a
        fine-grained PAT cannot be granted ``Checks`` permission, and Combined
        Status is empty for Actions-based CI (false green) — ADR-16 §D-4. The
        review token needs ``Actions: Read-only``.
        """
        pr_path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
        try:
            resp = await self._client.get(pr_path)
        except httpx.RequestError as exc:
            logger.warning("fetch_ci_status: GET %s failed: %s (fail-closed UNKNOWN)", pr_path, exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])
        if resp.status_code >= 400:
            logger.warning(
                "fetch_ci_status: GET %s -> %s (fail-closed UNKNOWN)", pr_path, resp.status_code
            )
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])
        try:
            head_sha = str(resp.json()["head"]["sha"])
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("fetch_ci_status: cannot parse head SHA: %s (fail-closed)", exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])

        runs_path = f"/repos/{pr.owner}/{pr.repo}/actions/runs"
        try:
            resp = await self._client.get(runs_path, params={"head_sha": head_sha})
        except httpx.RequestError as exc:
            logger.warning("fetch_ci_status: GET %s failed: %s (fail-closed)", runs_path, exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=head_sha, failing=[])
        if resp.status_code >= 400:
            # Deliberately does NOT say "check Actions:read on the token" any more.
            # It said that, and on 2026-08-17 it cost hours: the review PAT *had*
            # `Actions: Read-only`, and it was live (`GET /actions/workflows`, the
            # same permission, returned 200 on the same repo with the same token).
            # A log line that names one cause for a symptom with several is worse
            # than one that names none — so this one reports what happened and
            # leaves the diagnosis to the reader.
            logger.warning(
                "fetch_ci_status: GET %s -> %s (fail-closed; trying the GraphQL rollup)",
                runs_path,
                resp.status_code,
            )
            return CiStatus(state=CiState.UNKNOWN, head_sha=head_sha, failing=[])
        try:
            body = resp.json()
            workflow_runs = body["workflow_runs"] if isinstance(body, dict) else []
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("fetch_ci_status: cannot parse runs: %s (fail-closed)", exc)
            return CiStatus(state=CiState.UNKNOWN, head_sha=head_sha, failing=[])
        return _derive_ci_state(
            workflow_runs if isinstance(workflow_runs, list) else [],
            head_sha,
            _required_workflows_from_env(),
        )

    async def fetch_check_rollup(self, pr: PrRef) -> CheckRollup | None:
        """The head SHA + per-check rows + both clocks :func:`gate_admission` needs, or ``None``.

        One GraphQL request, which is the budget design v0.3.1 §A-2 sized for this read ("the
        trade -- one extra ``gh`` read per tick -- is deliberate"). The REST equivalent is three
        (``/pulls/{n}`` for the head, ``/actions/runs`` for the rows, ``/commits/{sha}`` for the
        commit clock), and REST has no field for the head's push time at all.

        **``None`` means "not read", never "no checks".** Every failure path -- transport, non-2xx,
        unparseable body, *a GraphQL ``errors`` array alongside partial data*, and *a ``contexts``
        page that reports ``hasNextPage``* -- returns ``None`` so the caller can tell an unread
        rollup from a measured-empty one (:class:`CheckRollup`). The last one is a partial read
        wearing the shape of a complete one: past 100 contexts the window drops the rest, so a
        build whose 101st check is pending or red would read as concluded-and-green. The page is
        refused rather than paginated -- the whole sweep fleet measures 6 contexts at most -- and
        refusing costs one deferral the caller would have taken anyway before this was wired.

        The partial-data case is not hypothetical: the sibling
        :meth:`_fetch_ci_status_graphql` omits ``contexts`` precisely because asking for them
        "returns partial data plus a ``FORBIDDEN`` error entry on exactly the private repos this
        fallback exists for". This method *must* ask for them, so instead of parsing a half-error
        response it refuses it. The conductor's fail direction for ``None`` is its pre-wiring
        behaviour (fire the gate), so a repo where this read is forbidden is exactly as it was.

        **Which clocks this returns, and what was measured (2026-09-09,
        ``SpirrowGames/spirrow-mindwire#236`` @ ``703b836``).**

        * ``head_committed_date`` <- ``commit.committedDate``. Exact. (Cross-checked against REST
          ``/commits/{sha}``: both ``2026-09-08T21:27:42Z``.)
        * ``head_pushed_at`` <- ``commit.pushedDate`` if non-null, else the PR's ``updatedAt``.
          :func:`gate_admission` documents the preference order as ``pushedDate`` -> REST
          ``head.repo.pushed_at`` -> REST ``updated_at``. **``pushedDate`` measured null** (GitHub
          stopped populating it), so the second element decides in practice -- and the middle one
          is skipped on measurement, not on convenience: ``head.repo.pushed_at`` is a
          *repository*-level field that moves when any branch is pushed. On the same PR it read
          ``21:47:09Z`` against a true push at ``~21:28:16Z`` (the CI run's ``created_at``) and a
          PR ``updatedAt`` of ``21:33:42Z`` -- i.e. the repo field was the *further* of the two
          from the fact being estimated, so taking it in preference would be worse, not more
          faithful.

        The residual in that substitution is stated here rather than smoothed over, because it
        biases one rule: ``updatedAt`` is an upper bound on the push time (pushing the head
        updates the PR, but so does a comment or a label), so ``push_age`` is under-estimated and
        R1a's grace window can be re-entered by any PR event. On a PR that genuinely has no CI
        configured, an event inside the window re-opens the grace instead of letting R1b conclude
        "no CI". The direction is the safe one -- DEFER (no model call, no thread record) rather
        than a spurious INVOKE -- and it is bounded by the next tick after the window, but it is a
        real difference from what the design assumed it would be reading, so the wiring PR
        reports it rather than the register absorbing it silently.
        """
        query = (
            "query($owner:String!,$name:String!,$number:Int!){"
            "repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){headRefOid updatedAt mergeable baseRefOid "
            "commits(last:1){nodes{commit{committedDate pushedDate "
            "statusCheckRollup{contexts(first:100){pageInfo{hasNextPage} nodes{__typename "
            "... on CheckRun{name status conclusion startedAt} "
            "... on StatusContext{context state createdAt}}}}}}}}}}"
        )
        variables: dict[str, Any] = {"owner": pr.owner, "name": pr.repo, "number": pr.number}
        try:
            resp = await self._client.post(
                "/graphql", json={"query": query, "variables": variables}
            )
        except httpx.RequestError as exc:
            logger.warning(
                "fetch_check_rollup: %s (unread; caller keeps its pre-gate default)", exc
            )
            return None
        if resp.status_code >= 400:
            logger.warning(
                "fetch_check_rollup: -> %s (unread; caller keeps its pre-gate default)",
                resp.status_code,
            )
            return None
        try:
            payload = resp.json()
        except ValueError as exc:
            logger.warning("fetch_check_rollup: malformed JSON: %s (unread)", exc)
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("errors"):
            # Partial data + an errors array. Refused rather than parsed -- see the docstring.
            errors = payload.get("errors")
            first = errors[0] if isinstance(errors, list) and errors else None
            logger.warning(
                "fetch_check_rollup: GraphQL returned errors (%s); treating the rollup as "
                "unread rather than as a measured-empty one",
                _error_element(first) or "unspecified",
            )
            return None
        try:
            pull = payload["data"]["repository"]["pullRequest"]
            head_sha = str(pull["headRefOid"])
            nodes = pull["commits"]["nodes"]
            commit = nodes[0]["commit"] if nodes else None
        except (KeyError, TypeError, IndexError) as exc:
            logger.warning("fetch_check_rollup: cannot parse: %s (unread)", exc)
            return None
        if not head_sha or not isinstance(commit, dict):
            return None
        committed = _parse_github_timestamp(commit.get("committedDate"))
        if committed is None:
            # The commit clock is ci_clock_start's last resort and is guaranteed to exist on any
            # commit; if it did not parse, the input to admission would be incomplete. Refuse.
            logger.warning("fetch_check_rollup: no committedDate on %s (unread)", head_sha[:12])
            return None
        pushed = _parse_github_timestamp(commit.get("pushedDate")) or _parse_github_timestamp(
            pull.get("updatedAt")
        )
        if pushed is None:
            logger.warning("fetch_check_rollup: no push clock for %s (unread)", head_sha[:12])
            return None
        rollup = commit.get("statusCheckRollup")
        contexts = rollup.get("contexts") if isinstance(rollup, dict) else None
        page = contexts.get("pageInfo") if isinstance(contexts, dict) else None
        if isinstance(page, dict) and page.get("hasNextPage") is True:
            # Only an explicit hasNextPage=true refuses. A *null* statusCheckRollup leaves ``page``
            # None and must still fall through to a measured-empty CheckRollup(rows=()) -- see
            # test_fetch_check_rollup_distinguishes_measured_empty_from_unread. Absent contexts is
            # not a truncated page, and conflating the two would take "no CI configured" away from
            # R1a / R1b.
            logger.warning(
                "fetch_check_rollup: >100 check contexts on %s; rollup truncated "
                "(unread; caller keeps its pre-gate default)",
                head_sha[:12],
            )
            return None
        raw_nodes = contexts.get("nodes") if isinstance(contexts, dict) else None
        rows = tuple(
            row
            for row in (_check_row(node) for node in (raw_nodes or []) if isinstance(node, dict))
            if row is not None
        )
        mergeable = pull.get("mergeable")
        base = pull.get("baseRefOid")
        return CheckRollup(
            head_sha=head_sha,
            head_committed_date=committed,
            head_pushed_at=pushed,
            rows=rows,
            head_conflicting=_MERGEABLE_TO_CONFLICTING.get(mergeable)
            if isinstance(mergeable, str)
            else None,
            base_sha=base if isinstance(base, str) else "",
        )

    async def fetch_head_summary(self, pr: PrRef) -> HeadSummary | None:
        """The head SHA, its commit clock and the aggregate CI state, or ``None`` if unread.

        One GraphQL request without ``contexts`` -- the shape :meth:`_fetch_ci_status_graphql`
        already uses because it is the one a fine-grained PAT may read on a private repository
        (T-unified-stop-watchdog, 2026-12-01: every Spirrow-VoxelWorld PR was unreadable to the
        stall-ledger through :meth:`fetch_check_rollup`). Every failure -- transport, non-2xx,
        unparseable body, a GraphQL ``errors`` array, a missing commit clock -- is ``None``.
        """
        query = (
            "query($owner:String!,$name:String!,$number:Int!){"
            "repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){headRefOid "
            "commits(last:1){nodes{commit{committedDate statusCheckRollup{state}}}}}}}"
        )
        variables: dict[str, Any] = {"owner": pr.owner, "name": pr.repo, "number": pr.number}
        try:
            resp = await self._client.post(
                "/graphql", json={"query": query, "variables": variables}
            )
        except httpx.RequestError as exc:
            logger.warning("fetch_head_summary: %s (unread)", exc)
            return None
        if resp.status_code >= 400:
            logger.warning("fetch_head_summary: -> %s (unread)", resp.status_code)
            return None
        try:
            payload = resp.json()
        except ValueError as exc:
            logger.warning("fetch_head_summary: malformed JSON: %s (unread)", exc)
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("errors"):
            errors = payload.get("errors")
            first = errors[0] if isinstance(errors, list) and errors else None
            logger.warning(
                "fetch_head_summary: GraphQL returned errors (%s) (unread)",
                _error_element(first) or "unspecified",
            )
            return None
        try:
            pull = payload["data"]["repository"]["pullRequest"]
            head_sha = str(pull["headRefOid"] or "")
            nodes = pull["commits"]["nodes"]
            commit = nodes[0]["commit"] if nodes else None
        except (KeyError, TypeError, IndexError) as exc:
            logger.warning("fetch_head_summary: cannot parse: %s (unread)", exc)
            return None
        if not head_sha or not isinstance(commit, dict):
            return None
        committed = _parse_github_timestamp(commit.get("committedDate"))
        if committed is None:
            logger.warning("fetch_head_summary: no committedDate on %s (unread)", head_sha[:12])
            return None
        rollup = commit.get("statusCheckRollup")
        state = rollup.get("state") if isinstance(rollup, dict) else None
        return HeadSummary(
            head_sha=head_sha,
            head_committed_date=committed,
            rollup_state=str(state) if state else None,
        )

    async def list_open_prs(self, owner: str, repo: str) -> OpenPrListing:
        """Every open PR in ``owner/repo``, following pagination (stall ledger msg-4685 §1).

        The request is :func:`~spirrow_mindwire.stall_ledger.heartbeat.build_open_pr_query`'s
        output, sent unchanged; only ``page`` is added to walk the pages. The builder is
        imported lazily so this module keeps no import-time dependency on the ledger.

        Fail direction is LOUD and whole-listing: any transport / non-2xx / non-list page
        raises :class:`OpenPrListingError`, because a listing missing its later pages
        would read as "those PRs closed" and close their ledger records. A row that is a
        dict but lacks a field :class:`OpenPr` needs is not dropped silently; it is
        counted in ``unrecognized`` so the caller's accounting invariant sees it.
        """
        from ..stall_ledger.heartbeat import build_open_pr_query

        rows = await self._open_pr_rows(build_open_pr_query(owner, repo))
        prs: list[OpenPr] = []
        unrecognized = 0
        for row in rows:
            parsed = _open_pr_row(owner, repo, row)
            if parsed is None:
                unrecognized += 1
            else:
                prs.append(parsed)
        return OpenPrListing(prs=tuple(prs), examined=len(rows), unrecognized=unrecognized)

    async def list_open_gate_prs(self, owner: str, repo: str) -> GatePrListing:
        """The same listing and failure contract as :meth:`list_open_prs`, read for 1c."""
        from ..stall_ledger.heartbeat import build_open_pr_query

        rows = await self._open_pr_rows(build_open_pr_query(owner, repo))
        prs: list[GatePr] = []
        unrecognized = 0
        for row in rows:
            parsed = _gate_pr_row(owner, repo, row)
            if parsed is None:
                unrecognized += 1
            else:
                prs.append(parsed)
        return GatePrListing(prs=tuple(prs), examined=len(rows), unrecognized=unrecognized)

    async def _open_pr_rows(self, query: Mapping[str, Any]) -> list[object]:
        """Every raw row of an open-PR listing, or :class:`OpenPrListingError`."""
        path = str(query["path"])
        base_params: dict[str, Any] = dict(query["params"])
        per_page = int(base_params["per_page"])
        out: list[object] = []
        page = 1
        while True:
            params = {**base_params, "page": page}
            try:
                resp = await self._client.get(path, params=params)
            except httpx.TimeoutException as exc:
                raise OpenPrListingError(f"GET {path}: {exc}", outcome="timeout") from exc
            except httpx.RequestError as exc:
                raise OpenPrListingError(f"GET {path}: {exc}", outcome="http_error") from exc
            if resp.status_code in (401, 403) and not _is_rate_limited(resp):
                raise OpenPrListingError(
                    f"GET {path} -> {resp.status_code}: {_error_detail(resp)}",
                    outcome="auth_failure",
                )
            if resp.status_code >= 400:
                raise OpenPrListingError(
                    f"GET {path} -> {resp.status_code}: {_error_detail(resp)}",
                    outcome="http_error",
                )
            try:
                rows = resp.json()
            except ValueError as exc:
                raise OpenPrListingError(
                    f"GET {path}: malformed JSON: {exc}", outcome="parse_error"
                ) from exc
            if not isinstance(rows, list):
                raise OpenPrListingError(
                    f"GET {path}: expected a list, got {type(rows).__name__}",
                    outcome="parse_error",
                )
            out.extend(rows)
            if len(rows) < per_page:
                break
            page += 1
        return out

    async def list_prs_by_head(self, owner: str, repo: str, branch: str) -> list[PrHeadRow]:
        """Every PR (open, closed or merged) whose head is exactly ``{owner}:{branch}``.

        ``GET /repos/{owner}/{repo}/pulls?state=all&head={owner}:{branch}&per_page=100``. The
        ``head`` filter is an exact match (it takes no prefix), so the caller asks once per
        candidate name (ADR-2026-10-09-23 D8, design v1.2 B-2). The head owner is the repository
        owner: PRs from forks are out of scope, because the loop only pushes to its own
        repository. One page is read: a hundred PRs on one head name does not happen.

        Fail-loud, and the caller classifies: a transport failure or non-2xx raises
        :class:`GitHubHTTPError` with the status and rate-limit hints filled in (so
        :func:`classify_http_error` can tell a throttle from a refusal); a 2xx body that is not
        a list of PR objects raises :class:`PrHeadListingShapeError`.
        """
        path = f"/repos/{owner}/{repo}/pulls"
        params: dict[str, str | int] = {
            "state": "all",
            "head": f"{owner}:{branch}",
            "per_page": 100,
        }
        try:
            resp = await self._client.get(path, params=params)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path} (head={owner}:{branch}): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} (head={owner}:{branch}) -> {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                rate_limited=_is_rate_limited(resp),
            )
        try:
            rows = resp.json()
        except ValueError as exc:
            raise PrHeadListingShapeError(f"GET {path}: malformed JSON: {exc}") from exc
        if not isinstance(rows, list):
            raise PrHeadListingShapeError(f"GET {path}: expected a list, got {type(rows).__name__}")
        out: list[PrHeadRow] = []
        for row in rows:
            if not isinstance(row, dict):
                raise PrHeadListingShapeError(f"GET {path}: row is {type(row).__name__}")
            number = row.get("number")
            state = row.get("state")
            merged_at = row.get("merged_at")
            if (
                not isinstance(number, int)
                or isinstance(number, bool)
                or not isinstance(state, str)
                or not (merged_at is None or isinstance(merged_at, str))
            ):
                raise PrHeadListingShapeError(
                    f"GET {path}: row lacks number/state/merged_at in the expected types"
                )
            out.append(PrHeadRow(number=number, state=state, merged_at=merged_at))
        return out

    async def _gate_request_rows(self, path: str, *, what: str) -> list[Any]:
        """Every row of a paginated list endpoint, or a classified :class:`GateRequestReadError`."""
        out: list[Any] = []
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                raise GateRequestReadError(
                    f"GET {path} ({what}): {exc}", transient=True, code="transient"
                ) from exc
            if resp.status_code >= 400:
                raise _gate_read_failure(f"GET {path} ({what})", resp)
            try:
                rows = resp.json()
            except ValueError as exc:
                raise GateRequestReadError(
                    f"GET {path} ({what}): malformed JSON: {exc}", transient=False, code="shape"
                ) from exc
            if not isinstance(rows, list):
                raise GateRequestReadError(
                    f"GET {path} ({what}): expected a JSON list, got {type(rows).__name__}",
                    transient=False,
                    code="shape",
                )
            out.extend(rows)
            if len(rows) < 100:
                return out
            page += 1

    async def fetch_review_request_events(self, pr: PrRef) -> list[ReviewRequestEvent]:
        """Every user ``review_requested`` event of ``pr``, oldest first (every page is read).

        ``GET /repos/{o}/{r}/issues/{n}/timeline``. Read only for a PR whose listing row names
        the gate's login among its requested reviewers (T-gate-fires-on-review-request §1).
        Fail-loud: any failure raises :class:`GateRequestReadError`, already classified.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/issues/{pr.number}/timeline"
        return _review_request_events(await self._gate_request_rows(path, what="timeline"))

    async def list_issue_comments(self, pr: PrRef) -> list[IssueCommentInfo]:
        """Every issue comment of ``pr`` (``GET /issues/{n}/comments``), fail-loud like above."""
        path = f"/repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments"
        out: list[IssueCommentInfo] = []
        for row in await self._gate_request_rows(path, what="issue comments"):
            if not isinstance(row, dict):
                continue
            body = row.get("body")
            user = row.get("user")
            login = user.get("login") if isinstance(user, dict) else None
            out.append(
                IssueCommentInfo(
                    body=body if isinstance(body, str) else "",
                    author_login=login if isinstance(login, str) else "",
                    created_at=_parse_github_timestamp(row.get("created_at")),
                )
            )
        return out

    async def post_issue_comment(self, pr: PrRef, body: str) -> None:
        """``POST /issues/{n}/comments`` once. A failure raises :class:`GitHubHTTPError`."""
        path = f"/repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments"
        try:
            resp = await self._client.post(path, json={"body": body})
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"POST {path} (issue comment): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"POST {path} (issue comment) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                rate_limited=_is_rate_limited(resp),
            )

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        """``GET /repos/{owner}/{repo}/pulls/{n}`` → terminality facts for the sweep's S0.

        Fail direction is neither the fail-loud of :meth:`fetch_pr_diff` nor the
        fail-soft ``[]`` of :meth:`fetch_pr_reviews`. It is a third thing, because the
        caller must be able to tell "GitHub says no such PR" from "GitHub did not
        answer" — the first is a finding, the second must produce no verdict at all.
        So every failure is returned as a :class:`PrResolution`, not raised:

        * ``404``                                        -> ``NOT_FOUND`` (definite)
        * any other non-2xx, incl. 401 / 403 / 429 / 5xx -> ``UNRESOLVABLE``
        * network error, malformed JSON                  -> ``UNRESOLVABLE``

        403 is grouped with the indeterminates on purpose. GitHub serves both "rate
        limited" and "you cannot see this repo" as 403, and neither is evidence that
        the PR is absent; reading a permissions problem as ``NOT_FOUND`` would file
        every unreadable-repo thread as a debt.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
        try:
            resp = await self._client.get(path)
        except httpx.RequestError as exc:
            logger.warning("fetch_pr_state: GET %s failed: %s (unresolvable)", path, exc)
            return PrState(ref=pr, resolution=PrResolution.UNRESOLVABLE)
        if resp.status_code == 404:
            return PrState(ref=pr, resolution=PrResolution.NOT_FOUND)
        if resp.status_code >= 400:
            logger.warning(
                "fetch_pr_state: GET %s -> %s (unresolvable): %s",
                path,
                resp.status_code,
                _error_detail(resp),
            )
            return PrState(ref=pr, resolution=PrResolution.UNRESOLVABLE)
        try:
            payload = resp.json()
        except ValueError as exc:
            logger.warning("fetch_pr_state: malformed JSON: %s (unresolvable)", exc)
            return PrState(ref=pr, resolution=PrResolution.UNRESOLVABLE)
        if not isinstance(payload, dict):
            return PrState(ref=pr, resolution=PrResolution.UNRESOLVABLE)

        state = str(payload.get("state") or "").lower()
        head = payload.get("head")
        head_sha = str(head.get("sha")) if isinstance(head, dict) and head.get("sha") else None
        raw_body = payload.get("body")
        body = raw_body if isinstance(raw_body, str) else None
        if state == "open":
            mergeable = payload.get("mergeable_state")
            return PrState(
                ref=pr,
                resolution=PrResolution.OPEN,
                head_sha=head_sha,
                mergeable_state=mergeable if isinstance(mergeable, str) else None,
                body=body,
            )
        if state != "closed":
            # A third state would mean the API contract moved under us. Refusing to
            # guess is the same rule as the 403 case above.
            logger.warning("fetch_pr_state: %s has unknown state %r", pr.slug, state)
            return PrState(ref=pr, resolution=PrResolution.UNRESOLVABLE)

        return PrState(
            ref=pr,
            resolution=PrResolution.CLOSED,
            closed_at=_parse_github_timestamp(payload.get("closed_at")),
            merged=bool(payload.get("merged")),
            head_sha=head_sha,
            merge_commit_sha=(
                str(payload["merge_commit_sha"])
                if isinstance(payload.get("merge_commit_sha"), str)
                else None
            ),
            body=body,
        )

    async def fetch_pr_reviews(self, pr: PrRef) -> list[ReviewInfo]:
        """``GET /repos/{owner}/{repo}/pulls/{n}/reviews`` → submitted reviews (paginated).

        Fail-soft: any network / non-2xx / parse failure returns ``[]`` — a debounce that cannot
        read the prior reviews simply proceeds to a full review (the safe, costlier path), unlike
        the fail-loud diff fetch / review submit. Pages of 100 are followed until a short page (a PR
        has far fewer than 100 reviews in practice, so this is usually a single request).
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews"
        out: list[ReviewInfo] = []
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                logger.warning("fetch_pr_reviews: GET %s failed: %s (fail-soft [])", path, exc)
                return []
            if resp.status_code >= 400:
                logger.warning(
                    "fetch_pr_reviews: GET %s -> %s (fail-soft [])", path, resp.status_code
                )
                return []
            try:
                rows = resp.json()
            except ValueError as exc:
                logger.warning("fetch_pr_reviews: malformed JSON: %s (fail-soft [])", exc)
                return []
            if not isinstance(rows, list) or not rows:
                break
            out.extend(_review_infos_from_rows(rows))
            if len(rows) < 100:
                break
            page += 1
        return out

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        """Fail-LOUD twin of :meth:`fetch_pr_reviews` (``GET /pulls/{n}/reviews``).

        The chatroom-replay discharge check (D-7, DESIGN v3 §2) NEEDS to
        distinguish "asked and got nothing" from "could not ask" — the
        fail-soft :meth:`fetch_pr_reviews` collapses both to ``[]``, which
        :func:`~spirrow_mindwire.github.reviews.landed` would then read as
        :attr:`~spirrow_mindwire.github.reviews.LandedState.NOT_LANDED` and
        authorise a re-POST at exactly the moment (a credential outage) when
        a duplicate POST is most likely (DESIGN v3 §2 fail-open trap).

        This variant raises :class:`GitHubHTTPError` on transport / non-2xx /
        parse failure, so the replay path can classify the exception via
        :func:`classify_http_error` and treat a TERMINAL read the same way it
        would treat a TERMINAL write: probe scope, and if environment,
        abort the turn without POSTing (D-7 msg-1987 §D-7).

        Deliberately implemented as a SEPARATE method rather than a mode
        parameter on :meth:`fetch_pr_reviews` (DESIGN v3 §3 constraint: "do not
        share the fail-soft and strict paths in one function"). Existing callers
        (round-cap accounting, ``_skip_unchanged_response``) keep the fail-soft
        semantics they were written against; only the replay-discharge site
        opts into the strict variant.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews"
        out: list[ReviewInfo] = []
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                raise GitHubHTTPError(f"GET {path} (reviews strict): {exc}") from exc
            if resp.status_code >= 400:
                raise GitHubHTTPError(
                    f"GET {path} (reviews strict) returned {resp.status_code}: "
                    f"{_error_detail(resp)}",
                    status_code=resp.status_code,
                    retry_after=_retry_after_seconds(resp),
                    rate_limited=_is_rate_limited(resp),
                )
            try:
                rows = resp.json()
            except ValueError as exc:
                raise GitHubHTTPError(
                    f"GET {path} (reviews strict): malformed JSON: {exc}"
                ) from exc
            if not isinstance(rows, list) or not rows:
                break
            out.extend(_review_infos_from_rows(rows))
            if len(rows) < 100:
                break
            page += 1
        return out

    async def find_cross_pr_head_bound_approves(
        self, pr: PrRef, *, reviewer_login: str
    ) -> CoverageLookup:
        """Which commits in ``pr``'s diff are covered by another PR's head-bound APPROVE.

        B-(a) marker resolution (msg-475 §2: "この計測は resolution ロジックの feasibility spike
        そのもの" — the same read-only API path the pre-implementation measurement proved out).

        For each commit sha in ``pr``'s commit list, ask GitHub which OTHER PRs the commit
        appears in (``GET /repos/{owner}/{repo}/commits/{sha}/pulls``). For each candidate PR
        that is NOT ``pr`` itself, fetch its reviews (:meth:`fetch_pr_reviews`) and keep only
        the ones where ``login == reviewer_login``, ``state == "APPROVED"`` and
        ``commit_id == sha`` — the head-bound rule (msg-456 §R-B: "``commit_id=17fbcd6`` = その
        内容自身の head に紐づいている"). Anything else (an APPROVE against a DIFFERENT head,
        or an APPROVE by a different reviewer) is not a head-bound APPROVE and does not count.

        D-1' (T-gate-verdict-not-a-function-of-its-input msg-8810): the reads used here are
        the STRICT twins (:meth:`_list_pr_commits_strict`, :meth:`_commit_pulls_strict`,
        :meth:`_list_pr_reviews_strict`), each failure caught on the spot, recorded in
        :attr:`CoverageLookup.read_failures` (label only) and skipped. The fail-soft twins are
        untouched for their other callers (DESIGN v3 §3: fail-soft and strict never share one
        function). The paragraphs below describe the fail-open contract, which is unchanged:

        Fail-soft: any network / non-2xx / parse failure on any of the underlying reads is
        logged and treated as "no coverage found". The whole method returns an empty
        ``coverage`` when the driver should fire without the marker (msg-473 §5 fail-open:
        "解決に失敗したら marker 無しで撃つ (defer しない)"). It does NOT raise — that would
        let a transient GitHub outage stop the gate from firing at all, which the fail-open
        rule forbids.

        The no-raise guarantee is **structural**, not just a property inherited from the
        callees. Every underlying read this method makes (``_list_pr_commits``,
        ``_commit_pulls``, :meth:`fetch_pr_reviews`) is *documented* fail-soft today, and
        an outer ``except Exception`` still wraps the loop so the promise the docstring
        makes holds even if one of the dependencies later regresses to raising — a
        regression this method's caller (:class:`~spirrow_mindwire.naysayer.pr_review
        .NaysayerPrReviewDriver.review`) already backstops with its own ``except`` for
        the same reason (msg-473 §5), but two independent guards on the fail-open
        contract is what the naysayer PR-gate on PR #245 asked to see. Pinned by
        ``test_find_cross_pr_head_bound_approves_never_raises_on_dependency_failure``.

        Ordering: results are deduplicated on ``(sha, other_pr)`` — the FULL
        :class:`PrRef` (owner + repo + number), not just the number — and returned in
        the traversal order of ``pr``'s commit list. GitHub's ``commits/{sha}/pulls``
        returns cross-fork associations, so PR #42 from the upstream repo and PR #42
        from a fork are two different rows that can share the same commit sha; a
        number-only key would collide those two into one. ``PrRef`` is a frozen
        dataclass ∴ hashable, so the tuple is a valid ``set`` element without extra
        canonicalisation. Duplicate suppression matters because the same sha can appear
        in the PR's commit list twice under an unusual merge topology, and the same
        OTHER PR can carry more than one APPROVE against the same head (e.g. a
        re-review + a debounce reuse); we want the marker to point at the *fact* of
        prior approval, not to list it four times. Pinned by
        ``test_find_cross_pr_head_bound_approves_dedup_across_forks``.

        ``reviewer_login`` is a parameter (not a module constant) because the caller — the
        driver — already owns the naysayer login for the debounce reuse path
        (``_review_login``). Passing it through here keeps that field the single source of
        truth: the debounce, the round-cap, and the B-(a) marker all name the same identity,
        or none does. Hard-coding it here would let the two fall out of sync.

        The inner :meth:`fetch_pr_reviews` call is cached per invocation on ``other_pr``
        alone. In a stacked-PR shape (this method's primary target, msg-456 §R-B) many
        commits in the reviewed PR reference the same parent PR; without this cache each
        one would re-fetch that parent's review list (the N+1 pattern the naysayer flagged
        on PR #245: msg-680 advisory + msg-692 objection). The cache is orthogonal to the
        ``(sha, other_pr)`` output dedup — that key cannot elide the fetch because it
        varies with ``sha``.

        Two failure surfaces bypass the cache to preserve the pre-cache implicit-retry
        semantics on transient outages. (a) A raised exception is caught locally and
        ``continue``d over — Bohr §5 T2 acceptance ③ / ④ mandate, kept as a future-
        regression belt after :meth:`fetch_pr_reviews`'s fail-soft contract may be
        weakened. (b) An empty return is not stored — :meth:`fetch_pr_reviews` fail-softs
        an HTTP failure (502, 4xx, malformed JSON) to ``[]`` today, so caching ``[]``
        would trap a transient outage on one commit into a silent-drop for every
        remaining commit referencing the same parent (the pr-gate naysayer's blocking
        objection on this PR's first VERDICT). A parent that legitimately has zero
        reviews still pays the pre-cache N+1 for its own ``other_pr``, no worse than the
        pre-cache behaviour. Cache lifetime is the single call (T2 §5 ⑤) — a longer-lived
        cache would judge fresh heads against stale review data, undoing exactly the
        head-tied APPROVE invariant this method exposes.
        """
        failures: list[str] = []
        coverage: list[CrossPrApproveCoverage] = []
        try:
            try:
                commits = await self._list_pr_commits_strict(pr)
            except Exception as commits_exc:
                logger.warning(
                    "B-(a) commits read failed for %s: %s (fail-open)", pr.slug, commits_exc
                )
                return CoverageLookup(read_failures=(_read_failure_label(commits_exc),))
            if not commits:
                return CoverageLookup()
            seen: set[tuple[str, PrRef]] = set()
            # Per-invocation cache of the FETCHED review list, keyed on ``other_pr``
            # alone. Different from ``seen`` above (which dedupes the OUTPUT rows on
            # ``(sha, other_pr)`` to preserve cross-fork identity): this cache dedupes
            # the INPUT — the ``fetch_pr_reviews(other_pr)`` HTTP call that ``seen``
            # cannot elide because its key includes ``sha``. A stacked PR that pulls
            # in N commits from the same parent would otherwise fetch that parent's
            # review list N times (the N+1 pattern the naysayer flagged on PR #245:
            # msg-680 advisory + msg-692 objection; T-gate-firing-... §5 T2).
            #
            # ⑤ Lifetime is bounded to this invocation. Not an instance attribute,
            #    not a module-global, not a process-lifetime store — so a subsequent
            #    fire on a different head cannot judge it against stale review data
            #    (the head-tied APPROVE invariant this method exists to expose is the
            #    same invariant a longer-lived cache would silently undermine: T2 §5 ⑤).
            # ③ Only *non-empty* successful returns of ``fetch_pr_reviews`` land
            #    here. Two failure surfaces both stay OUT of the cache:
            #    (a) an EXCEPTION out of ``fetch_pr_reviews`` — caught by the inner
            #        ``try`` below, ``continue``d over so the next commit for the
            #        same ``other_pr`` retries (the future-regression belt: T2 §5
            #        ③ / ④ mandate, Bohr msg-696 §1 "同じ病理を marker の取得側
            #        に生えさせない");
            #    (b) an EMPTY return ``[]`` — today's fail-soft manifestation.
            #        ``fetch_pr_reviews`` is documented fail-soft and returns ``[]``
            #        without raising on any HTTP error (502, 4xx, malformed JSON).
            #        The pre-cache N+1 code retried implicitly by calling the fetch
            #        afresh on every commit, so a first-commit 502 could recover on
            #        the second commit. Caching ``[]`` would trap that failure
            #        state and silently drop the marker for every remaining commit
            #        referencing the same parent — the exact regression the pr-gate
            #        naysayer objected to on this PR's first VERDICT. The
            #        ``if reviews:`` guard below preserves the pre-cache retry
            #        semantics: a truly empty parent (no reviews yet) pays the
            #        pre-cache N+1 for that ``other_pr`` alone, same as before, not
            #        worse. In the stacked-PR shape B-(a) targets, the parent
            #        carries an APPROVE by construction, so this fallback almost
            #        never triggers in the primary use case.
            reviews_cache: dict[PrRef, list[ReviewInfo]] = {}
            for sha in commits:
                try:
                    candidates = await self._commit_pulls_strict(pr.owner, pr.repo, sha)
                except Exception as pulls_exc:
                    logger.warning(
                        "B-(a) commit→pulls read failed for %s @ %s: %s (fail-open, skipped)",
                        pr.slug,
                        sha,
                        pulls_exc,
                    )
                    failures.append(_read_failure_label(pulls_exc))
                    continue
                for other_pr in candidates:
                    # Same-PR self-reference never counts as cross-PR coverage.
                    # ``other_pr`` may still have a different (owner, repo) — GitHub
                    # returns cross-fork associations — but we compare on
                    # ``(owner, repo, number)`` via the frozen dataclass equality,
                    # and the same-PR case is exactly what msg-478 §3's "自 PR は覆
                    # いにしない" spelled out.
                    if (
                        other_pr.number == pr.number
                        and other_pr.owner.lower() == pr.owner.lower()
                        and other_pr.repo.lower() == pr.repo.lower()
                    ):
                        continue
                    key = (sha, other_pr)
                    if key in seen:
                        continue
                    if other_pr in reviews_cache:
                        reviews = reviews_cache[other_pr]
                    else:
                        try:
                            reviews = await self._list_pr_reviews_strict(other_pr)
                        except Exception as inner_exc:
                            # Exception path (T2 §5 ③). Since D-1' (msg-8810) the read
                            # is strict, so every HTTP failure lands here: recorded as a
                            # read failure, and — as before — NOT cached, so a later
                            # commit against the same ``other_pr`` retries.
                            failures.append(_read_failure_label(inner_exc))
                            logger.warning(
                                "fetch_pr_reviews(%s) raised inside "
                                "find_cross_pr_head_bound_approves(%s); not caching "
                                "so a subsequent commit referencing the same PR can "
                                "retry: %s",
                                other_pr.slug,
                                pr.slug,
                                inner_exc,
                            )
                            continue
                        # Empty-return path. With the strict read ``[]`` now means "really
                        # no reviews"; the not-caching-``[]`` rule is kept unchanged
                        # anyway (msg-8810 D-1': do not widen the scope).
                        if reviews:
                            reviews_cache[other_pr] = reviews
                    # Every qualifying APPROVE is examined (PR-gate #556 round 1 obj 2): the
                    # row is still one per (sha, other_pr) and keeps the FIRST approval's
                    # ``approved_at`` as before, but the fingerprints of all of them are kept
                    # so a later matching APPROVE is not hidden behind an earlier one.
                    approvals = [
                        r
                        for r in reviews
                        if r.login == reviewer_login
                        and r.state == "APPROVED"
                        and r.commit_id == sha
                    ]
                    if approvals:
                        fingerprints = tuple(
                            fp
                            for fp in (parse_reviewed_diff_sha256_marker(r.body) for r in approvals)
                            if fp is not None
                        )
                        coverage.append(
                            CrossPrApproveCoverage(
                                sha=sha,
                                other_pr=other_pr,
                                approved_at=approvals[0].submitted_at,
                                prior_diff_sha256s=fingerprints,
                            )
                        )
                        seen.add(key)
            return CoverageLookup(coverage=coverage, read_failures=tuple(failures))
        except Exception as exc:
            # Structural fail-open belt: the callees are already fail-soft, but keeping
            # this outer catch means the docstring's "does NOT raise" promise holds
            # regardless of whether a future refactor changes a dependency's failure
            # policy (naysayer PR-gate on PR #245 correctness objection). ``Exception``
            # (not ``BaseException``) so ``KeyboardInterrupt`` / ``SystemExit`` /
            # ``asyncio.CancelledError`` still propagate as expected.
            logger.warning(
                "find_cross_pr_head_bound_approves(%s) raised unexpectedly: %s (fail-open [])",
                pr.slug,
                exc,
            )
            # The belt drops partial rows, as it always did; the failure itself is recorded.
            return CoverageLookup(read_failures=(*failures, _read_failure_label(exc)))

    async def _list_pr_commits_strict(self, pr: PrRef) -> list[str]:
        """Fail-LOUD twin of :meth:`_list_pr_commits` (msg-8810 D-1').

        Raises :class:`GitHubHTTPError` on transport / non-2xx / malformed JSON, so the B-(a)
        lookup can record that it could not look. A separate method, not a mode flag (DESIGN
        v3 §3); the fail-soft twin keeps its behaviour.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/commits"
        out: list[str] = []
        page = 1
        while True:
            rows = await self._get_rows_strict(path, page, what="commits strict")
            if not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sha = row.get("sha")
                if isinstance(sha, str) and sha:
                    out.append(sha)
            if len(rows) < 100:
                break
            page += 1
        return out

    async def _commit_pulls_strict(self, owner: str, repo: str, sha: str) -> list[PrRef]:
        """Fail-LOUD twin of :meth:`_commit_pulls` (msg-8810 D-1'); same row rules."""
        path = f"/repos/{owner}/{repo}/commits/{sha}/pulls"
        out: list[PrRef] = []
        page = 1
        while True:
            rows = await self._get_rows_strict(path, page, what="commit pulls strict")
            if not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                number = row.get("number")
                base = row.get("base") or {}
                base_repo = base.get("repo") if isinstance(base, dict) else None
                if not isinstance(base_repo, dict):
                    continue
                repo_name = base_repo.get("name")
                owner_data = base_repo.get("owner") or {}
                owner_login = owner_data.get("login") if isinstance(owner_data, dict) else None
                if not isinstance(number, int) or number <= 0:
                    continue
                if not isinstance(repo_name, str) or not repo_name:
                    continue
                if not isinstance(owner_login, str) or not owner_login:
                    continue
                out.append(PrRef(owner=owner_login, repo=repo_name, number=number))
            if len(rows) < 100:
                break
            page += 1
        return out

    async def _list_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        """Coverage-only strict reviews read (PR-gate #556 round 2 obj 1).

        Same row rules as :meth:`fetch_pr_reviews_strict`, but every page goes through
        :meth:`_get_rows_strict`, so a 2xx body that is not a JSON list (``{}``, ``null``, a
        scalar) RAISES and the B-(a) lookup records it as a failed read instead of reading it
        as "no reviews". A separate method so the shared :meth:`fetch_pr_reviews_strict` and
        its other strict callers (replay, auto-gate, stall ledger, loop runner) keep their
        contract unchanged (DESIGN v3 §3: one contract per function).
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews"
        out: list[ReviewInfo] = []
        page = 1
        while True:
            rows = await self._get_rows_strict(path, page, what="reviews coverage strict")
            if not rows:
                break
            out.extend(_review_infos_from_rows(rows))
            if len(rows) < 100:
                break
            page += 1
        return out

    async def _get_rows_strict(self, path: str, page: int, *, what: str) -> list[Any]:
        """One page of a JSON list endpoint, raising :class:`GitHubHTTPError` on any failure.

        Shared only by the strict coverage reads above. Unlike the fail-soft twins, a 2xx body that
        is not a JSON list (``{}``, ``null``, a scalar) RAISES: the lookup could not establish
        what the endpoint holds, so it must be recorded as a failed read, never read as an
        empty page that would make "could not look" look like ``ok-empty`` (PR-gate #556
        round 1 obj 1).
        """
        try:
            resp = await self._client.get(path, params={"per_page": 100, "page": page})
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path} ({what}): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} ({what}) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                rate_limited=_is_rate_limited(resp),
            )
        try:
            rows = resp.json()
        except ValueError as exc:
            raise GitHubHTTPError(f"GET {path} ({what}): malformed JSON: {exc}") from exc
        if not isinstance(rows, list):
            raise GitHubHTTPError(
                f"GET {path} ({what}): expected a JSON list, got {type(rows).__name__}"
            )
        return rows

    async def _list_pr_commits(self, pr: PrRef) -> list[str]:
        """``GET /repos/{owner}/{repo}/pulls/{n}/commits`` → shas in PR order (paginated).

        Fail-soft: any failure returns ``[]``. The caller (B-(a) marker resolution) treats an
        empty list as "no coverage" and fires without the marker, which is the correct
        fail-open behaviour — the marker is accountability, not a gate.
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/commits"
        out: list[str] = []
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                logger.warning("_list_pr_commits: GET %s failed: %s (fail-soft [])", path, exc)
                return []
            if resp.status_code >= 400:
                logger.warning(
                    "_list_pr_commits: GET %s -> %s (fail-soft [])", path, resp.status_code
                )
                return []
            try:
                rows = resp.json()
            except ValueError as exc:
                logger.warning("_list_pr_commits: malformed JSON: %s (fail-soft [])", exc)
                return []
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sha = row.get("sha")
                if isinstance(sha, str) and sha:
                    out.append(sha)
            if len(rows) < 100:
                break
            page += 1
        return out

    async def _commit_pulls(self, owner: str, repo: str, sha: str) -> list[PrRef]:
        """``GET /repos/{owner}/{repo}/commits/{sha}/pulls`` → PRs the commit appears in.

        Requires ``Accept: application/vnd.github.groot-preview+json`` on older GitHub API
        versions; the ``vnd.github+json`` we send by default already includes this data on
        current versions, so no extra header is needed. Paginated (usually one page — a
        commit rarely appears in many PRs).

        Fail-soft: any failure returns ``[]`` (same reasoning as :meth:`_list_pr_commits`).
        Cross-owner / cross-repo results (a fork's PR against this repo, seen for a shared
        commit) are preserved verbatim as :class:`PrRef` values — the caller compares on
        ``(owner, repo, number)`` so a foreign PR APPROVE remains identifiable.
        """
        path = f"/repos/{owner}/{repo}/commits/{sha}/pulls"
        out: list[PrRef] = []
        page = 1
        while True:
            try:
                resp = await self._client.get(path, params={"per_page": 100, "page": page})
            except httpx.RequestError as exc:
                logger.warning("_commit_pulls: GET %s failed: %s (fail-soft [])", path, exc)
                return []
            if resp.status_code >= 400:
                logger.warning("_commit_pulls: GET %s -> %s (fail-soft [])", path, resp.status_code)
                return []
            try:
                rows = resp.json()
            except ValueError as exc:
                logger.warning("_commit_pulls: malformed JSON: %s (fail-soft [])", exc)
                return []
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                number = row.get("number")
                base = row.get("base") or {}
                base_repo = base.get("repo") if isinstance(base, dict) else None
                if not isinstance(base_repo, dict):
                    continue
                repo_name = base_repo.get("name")
                owner_data = base_repo.get("owner") or {}
                owner_login = owner_data.get("login") if isinstance(owner_data, dict) else None
                if not isinstance(number, int) or number <= 0:
                    continue
                if not isinstance(repo_name, str) or not repo_name:
                    continue
                if not isinstance(owner_login, str) or not owner_login:
                    continue
                out.append(PrRef(owner=owner_login, repo=repo_name, number=number))
            if len(rows) < 100:
                break
            page += 1
        return out

    async def submit_review(
        self, pr: PrRef, *, event: ReviewEvent, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        """``POST /repos/{owner}/{repo}/pulls/{n}/reviews`` with a verdict event.

        ``commit_id`` (optional) is GitHub's own API parameter: when given, the review
        is attached to that commit instead of to whatever the PR head is when the POST
        arrives. It is sent only when not ``None``, so omitting it leaves the request
        body byte-identical to before. This client attaches no meaning to it — the
        caller that retries (``NaysayerPrReviewDriver._submit_review``) pins the POST
        to the same commit its ``landed()`` guard checks, so a head that moves between
        a lost-response POST and the retry cannot produce a second review
        (T-gate-review-submit-failure-handling msg-4781 item 3).

        On non-2xx the raised :class:`GitHubHTTPError` carries the header-derived
        ``retry_after`` and ``rate_limited`` fields (D-1) so the caller's classifier
        can tell a secondary-rate-limit 403 apart from a permission 403 without
        re-parsing the response.

        Single-attempt semantics: this method issues ONE POST per invocation.
        A caller that wants retries must add them behind an idempotency guard
        (T-gate-review-submit-failure-handling PR-B: retries and ``landed()``
        ship together, never separately, or a POST whose response leg drops
        can double-post — msg-1981 §4.2, msg-3275/msg-3276). The retry lives in
        the naysayer driver, not here: this method has no ``head_sha`` to scope a
        guard by, so a client-level retry would mistake an earlier head's review
        for this one's (msg-4780).
        """
        path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews"
        try:
            payload: dict[str, Any] = {"event": event.value, "body": body}
            if commit_id is not None:
                payload["commit_id"] = commit_id
            resp = await self._client.post(path, json=payload)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"POST {path} (review): {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"POST {path} (review) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                rate_limited=_is_rate_limited(resp),
            )
        try:
            body_json = resp.json()
        except ValueError as exc:
            raise GitHubHTTPError(f"POST {path} (review): malformed JSON: {exc}") from exc
        return body_json if isinstance(body_json, dict) else {"raw": body_json}

    async def probe_identity(self) -> int:
        """``GET /user`` — one call to answer "does this credential still speak to GitHub".

        Returns the HTTP status code (200 on success, 401 on a dead token, 403 on
        a suspended one, etc.). Never raises: a transport-level failure returns 0
        so the caller can distinguish "GitHub said no" (a real answer, one of the
        4xx codes) from "we could not ask" (an unknown, code 0). A **rate-limited**
        403 is reported as 0 rather than 403: GitHub answers a primary or secondary
        rate limit on ``GET /user`` with the same status a suspended token gets, and
        :func:`scope_from_probe` maps probe-403 to
        :class:`Scope.ENVIRONMENT_CREDENTIAL` — so without this the loop would raise
        a credential-suspended environment alert for a throttle that clears by
        itself. Rate limiting is exactly "we could not ask", so it collapses to the
        UNKNOWN code the fail-safe path already handles. Detection reuses
        :func:`_is_rate_limited` (``x-ratelimit-remaining: 0`` or ``Retry-After``),
        the same predicate the submit path uses, so the two cannot drift. D-1's scope-
        determination path treats status 200 as "credential lives → the terminal
        we just saw was TARGET-scoped", 401 as
        :class:`Scope.ENVIRONMENT_CREDENTIAL`, and 0 as :class:`Scope.UNKNOWN`
        (fail-safe: never quarantine on an unknown scope).

        This is the ONE additional network call the design commits to, and it
        fires only when a submit has already returned a TERMINAL classification.
        Normal-path cost is zero.
        """
        try:
            resp = await self._client.get("/user")
        except httpx.RequestError:
            return 0
        if resp.status_code == 403 and _is_rate_limited(resp):
            # Throttled, not suspended — "we could not ask", so answer UNKNOWN.
            return 0
        return int(resp.status_code)

    async def fetch_file_at(self, pr: PrRef, *, path: str, ref: str) -> str | None:
        """``GET /repos/{owner}/{repo}/contents/{path}?ref={ref}`` → raw file bytes at ``ref``.

        Reads one file as it stands at ``ref`` (callers: the naysayer driver's N3 config
        read and the N3 design-time reader). It was first written for the gate's
        citation-verification pass, which T-gate-blocks-on-miscounted-line-numbers
        removed (msg-10271 R-1); the fail directions below are kept as they were.

        Fail direction is fixed by design:

        * ``404`` → ``None``. "The path does not exist at ``ref``" is a definite,
          machine-readable answer distinct from "we could not ask".
        * any other non-2xx / network error → :class:`GitHubHTTPError` (fail-loud). A
          silent ``None`` here would let a GitHub outage look identical to "the path
          does not exist", so a caller could not tell a read failure from a real answer.

        The ``Accept: application/vnd.github.raw`` header asks the ``contents`` endpoint to
        return the raw bytes rather than the base64-wrapped JSON envelope. GitHub decodes
        the blob server-side so the driver can compare a specific line's text directly.

        URL construction. The GitHub ``/contents/{path}`` endpoint is a catch-all
        route: ``path`` must reach GitHub as ordinary URL path segments — a raw ``/``
        between ``Docs`` and ``T07-recorder-spec.md``, not the percent-encoded
        ``%2F``. Encoding the separator asks GitHub for a single file literally
        named ``Docs/T07-recorder-spec.md`` at the repository root, which always
        404s for any nested path. So each segment is encoded individually
        (``quote(seg, safe="")`` handles spaces and other reserved characters within
        a segment) and joined with a raw ``/``.

        The encoded bytes are then handed to :class:`httpx.URL` via its dedicated
        ``raw_path`` kwarg — the structured API for "authoritative, already-encoded
        URL bytes; use them literally in the request line". This is deliberately
        different from string-formatting the encoded path into a URL string and
        letting ``client.get(str)`` run it through httpx's URL parser: that path
        works today only because httpx's parser recognises ``%XX`` sequences and
        chooses not to double-encode them, which is not part of httpx's stable
        contract. ``raw_path`` bypasses the parser entirely — the bytes we build
        here are the bytes GitHub receives.

        ``ref`` is folded in via :meth:`httpx.URL.copy_merge_params`, so httpx
        applies query-string encoding to the value (SHA fragments that happen to be
        anything other than plain hex therefore round-trip correctly), still without
        the URL going through a string parser.

        Known limitations:

        * **GitHub Enterprise Server ``base_url`` prefix is dropped.** The absolute
          ``raw_path`` built here starts at ``/repos/...``, and
          :meth:`httpx.URL.copy_with` replaces the URL path wholesale rather than
          appending. A ``base_url`` configured as ``https://ghe.example.com/api/v3/``
          would therefore produce ``https://ghe.example.com/repos/...``, dropping
          the ``/api/v3`` routing prefix that GHES needs, so this client is not
          GHES-ready as written. Fix, when a GHES deployment is on the table: read
          ``self._client.base_url.raw_path`` and prepend it to the ``raw_path`` built
          here (stripping duplicated leading ``/``). Deferred as debt because no GHES
          deployment target is on the roadmap; landing dead code for a hypothetical
          deployment fails Principle 1.
        * **Exception message uses the decoded path (``url.path``), which is not
          copy-paste-ready for ``curl``.** Reserved characters in the file path
          (spaces, ``#``, ``?``) reach the exception string in their decoded form
          and would need to be re-encoded before an operator could paste the logged
          path into a shell. Accepted as an operability downgrade — actively
          monitored rather than permanently accepted — in exchange for removing
          the parallel ``contents_path`` string that would otherwise have to track
          ``raw_path`` in lockstep. Revisit trigger: ≥1 operator report of a
          broken copy-paste debug path within 3 weeks of this trade-off landing;
          the fix is to format a display-only encoded string from
          ``url.raw_path.decode("ascii")`` for the exception message.
        """
        # Encode each nested segment; join with raw '/' so GitHub's catch-all route
        # receives ``Docs/T07 spec.md`` as two segments, not one literal filename.
        encoded_path_segments = "/".join(quote(seg, safe="") for seg in path.split("/"))
        raw_path = (
            f"/repos/{quote(pr.owner, safe='')}/{quote(pr.repo, safe='')}"
            f"/contents/{encoded_path_segments}"
        ).encode("ascii")
        # Structured URL construction: authoritative encoded bytes via raw_path,
        # then httpx encodes the ref query value. No pre-encoded string ever reaches
        # httpx's URL-string parser.
        url = self._client.base_url.copy_with(raw_path=raw_path).copy_merge_params({"ref": ref})
        try:
            resp = await self._client.get(
                url,
                headers={"Accept": "application/vnd.github.raw"},
            )
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {url.path} (contents): {exc}") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {url.path} (contents) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                rate_limited=_is_rate_limited(resp),
            )
        return resp.text

    async def fetch_file_bytes_at(
        self, owner: str, repo: str, *, path: str, ref: str
    ) -> bytes | None:
        """Raw bytes of ``path`` at ``ref`` via ``contents`` (``None`` on 404, else fail-loud).

        Reads ``.naysayer-ignore`` (T-diff-cap-has-no-escape-for-indivisible-data-artifacts).
        Bytes, not text, so the caller decodes once and nothing is re-encoded on the way. URL
        construction is the one :meth:`fetch_file_at` documents.
        """
        segments = "/".join(quote(seg, safe="") for seg in path.split("/"))
        raw_path = (
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{segments}"
        ).encode("ascii")
        url = self._client.base_url.copy_with(raw_path=raw_path).copy_merge_params({"ref": ref})
        try:
            resp = await self._client.get(url, headers={"Accept": "application/vnd.github.raw"})
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {url.path} (contents): {exc}") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {url.path} (contents) returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        return resp.content

    async def fetch_compare_blob_shas(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> dict[str, str]:
        """``{filename: files[].sha}`` of the three-dot compare (JSON form), fail-loud.

        The 40-hex git blob sha of each changed file at the head side, which the
        ``.naysayer-ignore`` summary line carries as ``blob=``. GitHub lists at most 300
        files here; a file beyond that is simply absent, and its line says ``blob=unavailable``.
        """
        base_seg, head_seg = quote(base_ref, safe=""), quote(head_sha, safe="")
        path = f"/repos/{owner}/{repo}/compare/{base_seg}...{head_seg}"
        try:
            resp = await self._client.get(path)
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        try:
            files = resp.json().get("files") or []
        except (ValueError, AttributeError) as exc:
            raise GitHubHTTPError(f"GET {path}: unreadable body: {exc}") from exc
        out: dict[str, str] = {}
        for entry in files if isinstance(files, list) else []:
            if not isinstance(entry, dict):
                continue
            name, sha = entry.get("filename"), entry.get("sha")
            if isinstance(name, str) and isinstance(sha, str) and sha:
                out[name] = sha
        return out

    async def fetch_blob_bytes(self, owner: str, repo: str, sha: str) -> bytes:
        """Raw bytes of git blob ``sha`` (``git/blobs``, raw media type), fail-loud."""
        path = f"/repos/{owner}/{repo}/git/blobs/{quote(sha, safe='')}"
        try:
            resp = await self._client.get(path, headers={"Accept": "application/vnd.github.raw"})
        except httpx.RequestError as exc:
            raise GitHubHTTPError(f"GET {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubHTTPError(
                f"GET {path} returned {resp.status_code}: {_error_detail(resp)}",
                status_code=resp.status_code,
            )
        return resp.content


def _gate_pr_row(owner: str, repo: str, row: object) -> GatePr | None:
    """One listing row -> :class:`GatePr`, or ``None`` if it lacks a field 1c decides on.

    A missing ``body`` is GitHub's empty description, not a malformed row. A missing author is
    malformed: it decides the bot rule.
    """
    base_row = _open_pr_row(owner, repo, row)
    if base_row is None or not isinstance(row, dict):
        return None
    base = row.get("base")
    base_ref = base.get("ref") if isinstance(base, dict) else None
    user = row.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    user_type = user.get("type") if isinstance(user, dict) else None
    body = row.get("body")
    if not isinstance(base_ref, str) or not base_ref or not isinstance(login, str) or not login:
        return None
    return GatePr(
        ref=base_row.ref,
        draft=base_row.draft,
        head_sha=base_row.head_sha,
        base_ref=base_ref,
        body=body if isinstance(body, str) else "",
        author_login=login,
        author_type=user_type if isinstance(user_type, str) else "",
        created_at=base_row.created_at,
        requested_logins=_requested_logins(row.get("requested_reviewers")),
    )


def _requested_logins(raw: object) -> tuple[str, ...]:
    """``requested_reviewers`` -> the logins it names; anything malformed contributes nothing."""
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        login = item.get("login") if isinstance(item, dict) else None
        if isinstance(login, str) and login:
            out.append(login)
    return tuple(out)


def _gate_read_failure(what: str, resp: httpx.Response) -> GateRequestReadError:
    """Classify a non-2xx response of a review-request read (design v1.1 §B)."""
    status = resp.status_code
    transient = status >= 500 or status == 429 or _is_rate_limited(resp)
    return GateRequestReadError(
        f"{what} -> {status}: {_error_detail(resp)}",
        transient=transient,
        code="transient" if transient else f"http-{status}",
    )


def _review_request_events(rows: list[Any]) -> list[ReviewRequestEvent]:
    """The ``review_requested`` rows naming a user reviewer; other rows are not this reader's."""
    out: list[ReviewRequestEvent] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("event") != "review_requested":
            continue
        reviewer = row.get("requested_reviewer")
        actor = row.get("actor")
        event_id = row.get("id")
        requested = reviewer.get("login") if isinstance(reviewer, dict) else None
        actor_login = actor.get("login") if isinstance(actor, dict) else None
        actor_type = actor.get("type") if isinstance(actor, dict) else None
        if not isinstance(event_id, int) or isinstance(event_id, bool):
            continue
        if not isinstance(requested, str) or not isinstance(actor_login, str):
            continue
        out.append(
            ReviewRequestEvent(
                event_id=event_id,
                requested_login=requested,
                actor_login=actor_login,
                actor_type=actor_type if isinstance(actor_type, str) else "",
                created_at=_parse_github_timestamp(row.get("created_at")),
            )
        )
    return out


def _open_pr_row(owner: str, repo: str, row: object) -> OpenPr | None:
    """One listing row -> :class:`OpenPr`, or ``None`` if it lacks a field the type needs."""
    if not isinstance(row, dict):
        return None
    number = row.get("number")
    head = row.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    created = _parse_github_timestamp(row.get("created_at"))
    draft = row.get("draft")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    if not isinstance(head_sha, str) or not head_sha or created is None:
        return None
    if not isinstance(draft, bool):
        return None
    return OpenPr(
        ref=PrRef(owner=owner, repo=repo, number=number),
        draft=draft,
        head_sha=head_sha,
        created_at=created,
    )


def _check_row(node: dict[str, Any]) -> CheckRow | None:
    """One ``statusCheckRollup.contexts`` node -> a :class:`CheckRow`, or ``None`` if unusable.

    Handles both union members. ``CheckRun`` maps field-for-field (lowercased -- see the comment
    on :data:`_STATUS_CONTEXT_STATUS` for why lowercasing beats a lookup table);
    ``StatusContext`` carries only a ``state``, which the two projection maps turn into the
    status/conclusion pair :class:`CheckRow` is defined in terms of.

    An unknown ``__typename`` returns ``None`` -- dropped rather than guessed. Dropping is the
    conservative direction for both rules a row can influence: a dropped row cannot hold
    ``_concluded`` false (it could only ever have *delayed* the gate) and cannot make ``_red``
    true (it could only ever have *withheld* an INVOKE). A row shaped unexpectedly must not be
    able to invent a red CI and route an implementer at it.
    """
    typename = node.get("__typename")
    if typename == "CheckRun":
        conclusion_raw = node.get("conclusion")
        return CheckRow(
            name=str(node.get("name") or "<unnamed check>"),
            status=str(node.get("status") or "").lower(),
            conclusion=str(conclusion_raw).lower() if conclusion_raw else None,
            started_at=_parse_github_timestamp(node.get("startedAt")),
            # CheckRun has no ``createdAt`` in the GraphQL schema; CheckRow's contract already
            # says a row may contribute nothing to the clock, and a queued run is exactly that.
            created_at=None,
        )
    if typename == "StatusContext":
        state = str(node.get("state") or "").upper()
        if state not in _STATUS_CONTEXT_STATUS:
            return None
        return CheckRow(
            name=str(node.get("context") or "<unnamed status>"),
            status=_STATUS_CONTEXT_STATUS[state],
            conclusion=_STATUS_CONTEXT_CONCLUSION[state],
            started_at=None,
            created_at=_parse_github_timestamp(node.get("createdAt")),
        )
    return None


def _parse_github_timestamp(raw: object) -> datetime | None:
    """GitHub's ``2026-08-30T01:02:03Z`` → an aware :class:`datetime`, or ``None``.

    Returns ``None`` rather than raising on anything unparseable: the sweep's caller
    already treats a missing terminal time as "cannot classify", which is the same
    safe outcome, and a malformed timestamp on one PR must not abort the whole run.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("unparseable GitHub timestamp %r", raw)
        return None


def _error_element(element: object) -> str:
    """One entry of GitHub's ``errors`` array as text — entries are strings OR objects."""
    if isinstance(element, str):
        return element.strip()
    if isinstance(element, dict):
        for key in ("message", "code"):
            value = element.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _error_detail(resp: httpx.Response) -> str:
    """Best-effort extraction of a GitHub error string — ``message`` AND ``errors``.

    GitHub puts the GENERIC reason in ``message`` and the DISCRIMINATING one in ``errors``.
    The same-identity review refusal is the case that matters here::

        {"message": "Unprocessable Entity",
         "errors": ["Review Can not request changes on your own pull request"],
         "status": "422"}

    Returning ``message`` alone therefore threw away the only text a caller can branch on,
    which made :meth:`NaysayerPrReviewDriver._submit_review`'s COMMENT backstop **dead code**:
    it matches on ``"own pull request"``, a string that could never reach the exception. The
    unit test for that backstop stayed green only because it fabricated the message itself.
    Measured on PR #194 head 054eeaf, 2026-08-29 (thread ``T-pr-review-spirrow-mindwire-194``
    msg-2037): the verdict leg raised, the fallback did not fire, and the driver exited 1.

    So ``errors`` is appended whenever present. Deliberately NOT truncated on this branch —
    the discriminating entry can be last, and cutting it would restore the original bug.
    """
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    if not (isinstance(body, dict) and "message" in body):
        return str(body)[:500]
    detail = str(body["message"])
    raw_errors = body.get("errors")
    entries = raw_errors if isinstance(raw_errors, list) else []
    extras = [text for text in (_error_element(e) for e in entries) if text]
    return f"{detail}: {'; '.join(extras)}" if extras else detail


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """Parse ``Retry-After`` (delta-seconds; the HTTP-date form is not emitted by GitHub).

    Returns ``None`` when absent or unparseable. GitHub's rate-limit response uses
    the delta-seconds form for the secondary rate limit; the HTTP-date form is
    permitted by RFC 9110 but not observed here, and treating an unparseable value
    as "no hint" is the same fail-safe direction as no header at all.
    """
    raw = resp.headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw.strip())
    except (ValueError, AttributeError):
        return None


def _is_rate_limited(resp: httpx.Response) -> bool:
    """Return ``True`` when the response indicates a GitHub rate-limit exhaustion.

    Two signals count as "rate limited":

    - ``x-ratelimit-remaining: 0`` (primary rate limit exhausted, common on 403)
    - a truthy ``Retry-After`` header (secondary rate limit / throttle)

    Either alone is enough. This is the fact D-1 uses to tell a throttled 403
    (retryable) from a permission-denied 403 (terminal), so it must NOT be
    driven off the status code alone.
    """
    remaining = resp.headers.get("x-ratelimit-remaining")
    if remaining is not None and remaining.strip() == "0":
        return True
    return _retry_after_seconds(resp) is not None


class Retryability(StrEnum):
    """Whether a :class:`GitHubHTTPError` will plausibly succeed on a later attempt.

    ``RETRYABLE`` = transient (network, 5xx, 429, throttled 403). ``TERMINAL`` =
    the same request will produce the same outcome without external intervention
    (permission-denied 401/403, 404, 422). This is the ONE axis D-1's static
    table decides; the ``scope`` axis (environment vs target) is decided later
    by a probe when — and only when — the outcome is TERMINAL.
    """

    RETRYABLE = "retryable"
    TERMINAL = "terminal"


def classify_http_error(exc: GitHubHTTPError) -> Retryability:
    """Map a :class:`GitHubHTTPError` to :class:`Retryability`.

    The one axis D-1's static table decides. Rules:

    - ``status_code is None`` (transport-layer :class:`httpx.RequestError`) → RETRYABLE
    - 429 → RETRYABLE (rate limit; ``Retry-After`` respected upstream)
    - 5xx → RETRYABLE
    - 403 with ``rate_limited`` set → RETRYABLE (secondary rate limit)
    - anything else (401 / 403 without rate-limit hint / 404 / 422 / 4xx) → TERMINAL

    Deliberately narrow: RETRYABLE means "the same call may succeed on a later
    try"; it does NOT decide whether to actually retry (retries + idempotency
    ship together in PR-B, msg-3276) or whether the failure is thread-scoped
    (that is D-1's ``scope`` probe). A caller that sees TERMINAL should hand to
    the scope probe / D-7 abort path.
    """
    status = exc.status_code
    if status is None:
        return Retryability.RETRYABLE
    if status == 429:
        return Retryability.RETRYABLE
    if 500 <= status < 600:
        return Retryability.RETRYABLE
    if status == 403 and exc.rate_limited:
        return Retryability.RETRYABLE
    return Retryability.TERMINAL


class Scope(StrEnum):
    """Whether a terminal HTTP failure belongs to the environment or the target.

    The concrete mapping lives in :func:`scope_from_probe` — read that function
    for the truth table. This class docstring is a summary, not the spec, and
    must not be relied on where the two disagree.

    ``ENVIRONMENT_CREDENTIAL`` / ``ENVIRONMENT_PERMISSION`` = the fault does not
    belong to *this* thread — the token is dead or suspended (credential), or
    the credential is fine but lacks access to *this* repo (permission). In
    either case the same fault will greet every other thread the credential
    touches, and quarantining a thread for it is a false attribution (D-4).
    Note that a permission gap on *this repo* is deliberately classified as
    ENVIRONMENT_PERMISSION, not TARGET, per msg-1987 Q2-B — the gap is not
    caused by anything this thread did, so alerting is the right response.

    ``TARGET`` = the fault belongs to this specific PR: currently only 422 with
    a live probe (same-identity, PR closed mid-flight, etc.). If future policy
    treats other statuses as target-scoped, update :func:`scope_from_probe`
    first and this docstring in the same commit.

    ``UNKNOWN`` is the fail-safe: reserved for when the scope probe itself could
    not run (network / another 5xx). Callers must NOT AFFIRMATIVELY classify
    UNKNOWN as either concrete value — routing an UNKNOWN through the
    ENVIRONMENT alert-only path would silently suppress a possible TARGET
    fault, and routing it through the TARGET suppression-marker path would
    permanently poison the head on a merely transient probe failure. UNKNOWN
    itself is not a decision; it means "no decision was made". The default
    quarantine that follows a raw :class:`GitHubHTTPError` is the fall-through
    the process already had, not an affirmative TARGET classification — see
    :func:`scope_from_probe` "未分類は必ず 1" for the rationale.
    """

    ENVIRONMENT_CREDENTIAL = "environment/credential"
    ENVIRONMENT_PERMISSION = "environment/permission"
    TARGET = "target"
    UNKNOWN = "unknown"


def scope_from_probe(failure_status: int | None, probe_status: int) -> Scope:
    """Decide :class:`Scope` from a submit failure + the ``probe_identity()`` result.

    Truth table (DESIGN v3 §3 axes, mapping the two facts we can observe onto
    the four :class:`Scope` values):

    - ``probe_status == 401`` → :attr:`ENVIRONMENT_CREDENTIAL` (token itself is
      dead; the same fault greets every repo this credential touches).
    - ``probe_status == 403`` → :attr:`ENVIRONMENT_CREDENTIAL` (token is
      *suspended* at the credential level — SAML enforcement, GitHub abuse
      detection, org disablement. Same blast radius as a dead token, so the
      same key is used; msg-1987 Q2-B). ``probe_identity`` explicitly documents
      that a suspended token returns 403 from ``GET /user``.
    - ``probe_status == 200`` and ``failure_status in {403, 404}`` →
      :attr:`ENVIRONMENT_PERMISSION` (credential lives, but has no access to
      *this* repo — a repo-scoped gap that is nonetheless not "this thread's
      fault"; msg-1987 Q2-B rationale).
    - ``probe_status == 200`` and ``failure_status == 422`` → :attr:`TARGET`
      (the token is fine and this repo works; the failure is about this
      specific PR — same-identity guard, deleted PR, etc.).
    - ``probe_status == 0`` (transport-level probe failure) → :attr:`UNKNOWN`
      (the scope-determination call itself did not run; fail-safe: do not
      affirmatively classify).
    - Anything else (a probe returning 5xx, an unexpected 4xx) → :attr:`UNKNOWN`
      for the same reason.

    Callers use the returned value to decide whether the terminal failure is
    thread-scoped (:attr:`TARGET` → re-raise :class:`TargetTerminalError`) or
    environment-scoped (:attr:`ENVIRONMENT_*` → :class:`EnvironmentTerminalError`
    → alert without quarantine, exit code 2). :attr:`UNKNOWN` is NOT a
    decision: callers re-raise the underlying :class:`GitHubHTTPError`
    unchanged, which falls through the daemon's default catch-all (exit code
    1 → quarantine). That is the DESIGN v3 §3 "未分類は必ず 1" rule — the
    default path is the same one an unclassified error would have hit before
    this scoping existed, so UNKNOWN preserves the pre-existing behaviour
    rather than affirmatively routing to TARGET or ENVIRONMENT. Never route a
    fault through the alert-only path unless the probe positively proves it
    is environment, and never treat it as target unless the probe positively
    proves it is target.
    """
    if probe_status == 401:
        return Scope.ENVIRONMENT_CREDENTIAL
    if probe_status == 403:
        # Suspended credential (SAML / abuse protection / org disablement).
        # Semantically the same as 401 for our purposes: the token itself
        # cannot speak to GitHub anywhere, so every repo it touches is
        # equally blocked. Route to the credential-level key.
        return Scope.ENVIRONMENT_CREDENTIAL
    if probe_status == 200:
        if failure_status in (403, 404):
            return Scope.ENVIRONMENT_PERMISSION
        if failure_status == 422:
            return Scope.TARGET
        # 401 with a probe of 200 is a contradiction (the same credential just
        # said "unauthorised" and "OK" in adjacent calls). Fail-safe UNKNOWN
        # rather than picking a side and being wrong.
        return Scope.UNKNOWN
    return Scope.UNKNOWN


class EnvironmentTerminalError(GitHubError):
    """A GitHub write failed with an ENVIRONMENT-scoped terminal fault.

    Raised by the naysayer driver when :func:`classify_http_error` returns
    :attr:`Retryability.TERMINAL` AND :func:`scope_from_probe` returns one of
    the :attr:`Scope.ENVIRONMENT_CREDENTIAL` / :attr:`Scope.ENVIRONMENT_PERMISSION`
    values. The daemon entry point catches this specifically to (a) emit the
    machine-readable payload line the PowerShell wrapper parses for its dedup
    key and (b) exit with code 2 — the signal that means "do NOT quarantine,
    alert instead" (DESIGN v3 §3).

    Fields carry the information the wrapper's alert body / dedup key needs:
    ``scope`` selects between the ``__github_credential__`` / repo-scoped
    ``__github_permission__/<owner>/<repo>`` alert keys (msg-1987 Q2-B), and
    ``pr`` / ``status_code`` supply the failure fingerprint.

    Deliberately does NOT subclass :class:`GitHubHTTPError`: existing
    ``except GitHubHTTPError`` handlers must NOT catch an environment
    terminal (they would quarantine the thread on an environment fault,
    which is exactly the failure mode this PR exists to prevent). Callers
    that need to handle both must catch :class:`GitHubError`.
    """

    def __init__(
        self,
        *,
        pr: PrRef,
        scope: Scope,
        status_code: int | None,
        message: str,
    ) -> None:
        super().__init__(message)
        self.pr = pr
        self.scope = scope
        self.status_code = status_code


class TargetTerminalError(GitHubHTTPError):
    """A GitHub write failed with a TARGET-scoped terminal fault (post-classification).

    Raised by the naysayer driver's submit path when :func:`classify_http_error`
    returned :attr:`Retryability.TERMINAL` AND :func:`scope_from_probe` returned
    :attr:`Scope.TARGET` — i.e. we have positive evidence that the failure
    belongs to *this* PR, not the environment. Subclasses :class:`GitHubHTTPError`
    so existing ``except GitHubHTTPError`` handlers keep working while callers
    that need the scope decision can catch this specific type.

    Using an explicit typed class rather than a status-code test at the caller
    prevents an :attr:`Scope.UNKNOWN` (probe failed) from silently collapsing
    into TARGET — a caller that keys on ``isinstance(exc, TargetTerminalError)``
    only sees the type when the probe positively proved TARGET.
    """

    def __init__(self, source: GitHubHTTPError) -> None:
        # Preserve the raw exception's retry hints for observability parity;
        # pass them through the base constructor so the fields are initialised
        # once (not written to defaults then overwritten). msg-3281 advisory.
        super().__init__(
            str(source),
            status_code=source.status_code,
            retry_after=source.retry_after,
            rate_limited=source.rate_limited,
        )


__all__ = [
    "COMPARE_FILES_CAP",
    "ISSUE_LIST_PAGE_LIMIT",
    "PR_FILES_LIST_CAP",
    "CiState",
    "CiStatus",
    "CompareFacts",
    "CrossPrApproveCoverage",
    "EnvironmentTerminalError",
    "GateRequestReadError",
    "GitHubClient",
    "GitHubError",
    "GitHubHTTPError",
    "GitHubReviewClient",
    "IssueCommentInfo",
    "PrFileList",
    "PrHeadListingShapeError",
    "PrHeadRow",
    "PrMergeFacts",
    "PrRef",
    "PrResolution",
    "PrRoutingFacts",
    "PrState",
    "Retryability",
    "ReviewEvent",
    "ReviewInfo",
    "ReviewRequestEvent",
    "Scope",
    "TargetTerminalError",
    "classify_http_error",
    "github_token",
    "naysayer_github_token",
    "parse_pr_ref",
    "scope_from_probe",
]
