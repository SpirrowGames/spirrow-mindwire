"""Composition-root preflight — P0/P3/P2/P1 (T-drop-branch-prediction-from-allowlist §3;
P3 from T-secret-guard-unarmed-in-every-implementer-clone msg-5342 §4).

Called by :func:`spirrow_mindwire.loop_runner.run_loop` /
:func:`spirrow_mindwire.loop_runner.run_conductor` before the daemon spawns any
adapter session. On any failure this raises :class:`PreflightError`
(``SystemExit``) — the world's premise is broken (not this particular command),
so the right response is to halt the daemon, never to retry or degrade
silently. This is the asymmetric side of the design (msg-1265 §4, Bohr): a
prediction ("which branch would this push touch?") is genuinely hard, but a
precondition ("does this repo have the server-side protection I'm relying
on?") is 1 API call.

**Scope of guarantee — READ THIS BEFORE TRUSTING IT** (msg-1274 §1).
This module is a **start-time precondition check on the checkout as it stands
right now**, not a per-turn wire-level enforcement:

* **P2 is measured against the ``.git/config`` snapshot at daemon start.** A
  remote added or repointed *during a session* (``git remote add attacker
  https://…`` / ``git remote set-url origin …``) is NOT re-checked here. Nor
  is a raw ``git push https://…/other-repo main`` — the destination URL comes
  from the command line, not from ``.git/config``. **P2-2 (msg-1270) explicitly
  demanded coverage of both**; PR #159 does NOT deliver it. See "Explicitly
  out of scope" below for why.

* **P1 reads GitHub's rules for exactly the repos P2 saw at start.** A remote
  added later — even one under ``https://github.com/SpirrowGames/`` — is not
  vetted for ``guard-default-branch`` presence or ``bypass=never``. The
  "server-side protection" guarantee this module offers is "the repos this
  checkout is pointed at right now are protected", not "any repo a push might
  reach is protected".

Four checks, in one order so the earliest failure is the loudest:

* **P0** — the implementer's ``repo_dir`` is not the daemon's own checkout.
  Two different clones. The safety story ("a chained ``git checkout main &&
  git reset --hard`` burns a throwaway clone, reflog restores") stops holding
  the moment the daemon runs against its own code. The check compares BOTH
  (a) the resolved absolute paths (literal equality) AND (b) the git
  toplevels (msg-1296 naysayer follow-up): a ``repo_dir`` that is a
  subdirectory of ``daemon_root`` with no ``.git`` of its own would satisfy
  (a) — the paths differ — while ``git -C repo_dir <cmd>`` still walks
  upward and finds the daemon's ``.git``. (b) closes that bypass.

* **P3** — ``repo_dir`` is armed with the secret guard: ``core.hooksPath``
  (the effective value, as git itself reads it) is set and non-empty, and
  the directory it names (a relative value is resolved against the repo's
  toplevel, where git runs hooks) contains a regular FILE named
  ``pre-commit``. The directory existing is not enough: the shared
  ``githooks/`` directory also carries git-lfs's ``post-*`` / ``pre-push``
  hooks, so "a hooks dir is configured" proves nothing about the pre-commit
  guard. Windows has no meaningful exec bit, so only "is a file" is checked.
  T-secret-guard-unarmed-in-every-implementer-clone (msg-2864 / msg-5342
  §4): ``core.hooksPath`` is per-clone and is not carried by ``git clone``,
  so every autonomous ``*-impl`` clone ran unarmed while the operator's own
  clone was armed. The sweep wrapper writes the candidate's ``repo_dir``
  into ``[loop].repo_dir`` before each daemon start, so this check runs per
  dispatch against exactly the clone that will be committed in, and a new
  clone added to the sweep is caught on its first dispatch instead of
  silently joining the unarmed set. Remediation: run the guard's
  ``install_githooks.sh`` naming that clone.

  The same directory must also hold the force-push guard
  (T-force-push-silently-overwrites-with-no-fail-loud-boundary, D-prime §4-prime): a
  ``pre-push`` that (1) is a regular file, (2) carries the marker line
  ``# mindwire-guard: non-ff-expect v1`` and (3) git can actually run — on
  POSIX the exec bit (``os.access(X_OK)``), on Windows a first line starting
  with ``#!`` (Git for Windows ignores the exec bit and refuses to spawn a
  hook without a shebang: measured on 2.54.0.windows.1, "cannot spawn …
  Exec format error"). A marker in a file git cannot run is not an armed
  guard. The guard refuses a non-fast-forward push or a ref deletion unless
  ``MINDWIRE_PUSH_EXPECT`` names the remote head it expects to overwrite.
  That variable grants nothing: force-push and ref deletion stay Tier C
  under ADR-2026-05-23-07 and the loop does not perform them; the hook only
  keeps even an approved force-push from overwriting a head it did not
  expect. P3 asserts the hook is armed; it does not widen what the loop may
  push.

  What P3 does NOT do (msg-5342 §4, kept out deliberately): it does not run
  either hook (``git hook run``) and does not read any commit's or push's
  rc, so the production path gets no diagnostic side channel. ``pre-commit``
  is checked by NAME only: any regular file called ``pre-commit`` passes
  whatever it contains, and ``core.hooksPath`` is not compared against an
  expected directory (that would need a new config item). ``pre-push`` is
  checked by marker, not by behaviour; that it actually refuses is what
  ``spirrow_mindwire.probe_prepush_guard`` verifies per clone. Accepted
  residual weakness: a worktree created by hand (not dispatched by the loop)
  is never checked, and ``extensions.worktreeConfig`` can give a worktree its
  own ``core.hooksPath``.

* **P2** — every remote URL in ``repo_dir``'s ``.git/config`` at start is
  under ``https://github.com/SpirrowGames/``. Tier-C decide 2026-08-19
  msg-1270 option β: network-boundary enforcement, not credential-scope
  enforcement. R-1 measured the loop's PAT is a classic ``gho_`` OAuth token
  with scope ``repo``, so the credential does not itself bound reach — the
  URL does, and only for the remotes that existed at start.

* **P1** — the default branch of each remote's repo has the three required
  rule types (``deletion`` / ``non_fast_forward`` / ``pull_request``), AND
  for each required type at least one ruleset that provides it is BOTH
  ``enforcement == "active"`` (not ``evaluate`` / ``disabled``) AND
  ``current_user_can_bypass == "never"`` from the loop identity. The
  enforcement check is load-bearing (msg-1300 naysayer finding): the
  ``rules/branches/{b}`` endpoint returns rules from both ``active`` and
  ``evaluate`` rulesets, so a rule appearing in the response does NOT mean
  the server will block the write — an ``evaluate``-mode ruleset logs
  violations without blocking, and would satisfy the earlier bypass-only
  check while providing no actual protection. The
  provider-to-required-type coupling is load-bearing (msg-1291 naysayer
  finding): checking "types present" and "some ruleset on the branch is
  unbypassable" as independent conditions fails-open when a required type
  is provided only by Classic Branch Protection (which the API returns
  without ``ruleset_id``, so it satisfies "types present" but is invisible
  to the ruleset bypass-check), and over-denies when an unrelated
  bypassable ruleset (e.g. an informational ``commit_message_pattern``) is
  present on the same branch. "Rules present" is not enough: if the loop
  can bypass the ruleset that provides the rule, the rule does not protect
  it — and if a ruleset the loop can bypass provides an entirely different
  rule, halting on it is over-deny theatre.

P3 runs right after P0 and before the network-touching P1 (msg-5342 §4): it
is one local ``git config`` read plus one ``stat``. P2 and P1 run in this
order because P2 gates P1's *scope*: P1 asks GitHub
about specific repos, and asking about a repo P2 has already rejected only
adds a way for a bad-owner probe to fail slower. P0 comes first because it's
the cheapest and the one whose failure means "your daemon configuration is
broken, do not proceed", which subsumes both P1 and P2.

**Explicitly out of scope — the P2-2 gap** (msg-1274 §1, Tier-C decide option
(gamma) = accept-and-document). Full P2-2 coverage would require the
classifier to parse every ``git push`` destination and every ``git remote
add|set-url`` mid-session and reject a non-SpirrowGames URL. That
reintroduces exactly the shell-argument-prediction machinery this whole task
removed (P2-3: "境界検査が予測に化けるなら option-β は失敗"). Given today's
measurement — org ruleset covers all 21 SpirrowGames default branches, no
personal repo on ``takahito-spirrowgames`` — the residual exposure has TWO
distinct shapes (msg-1296 naysayer follow-up corrected a blind spot in the
earlier phrasing that named only the first):

  (1) **Dynamic-destination bypass to any branch on an org-external repo.**
      A ``git remote add`` / ``set-url`` / URL-direct ``git push`` inside a
      session lands wherever the ``repo`` scope reaches. Today the token
      cannot reach any external repo it does not already have push access
      to — but ``takahito-spirrowgames`` could gain a personal repo, or a
      collaboration invite could arrive, and those would become reachable.

  (2) **Native push to a non-default branch on an ORG-INTERNAL repo.**
      Removing ``branch_glob`` means the allow-list no longer restricts
      which branch the loop pushes to. The ``guard-default-branch``
      GitHub ruleset covers ``~DEFAULT_BRANCH`` only. So the loop can
      natively push (or force-push) to ``release/*`` / ``production`` /
      ``gh-pages`` / any non-default branch on a SpirrowGames repo. This
      is by design of the Tier-C decide (msg-1265 §5 I-1: "main への push
      ... が拒否されること"): the server-side guarantee is scoped to
      ``main``, and other branches are governed by PR review workflow and
      any repo-local rulesets, not by this preflight. If a project needs
      the loop kept off a non-default branch, add a ruleset (org- or
      repo-level) covering that branch pattern — a ruleset-addition task,
      not an implementer-code task.

Takahito accepted both gaps on 2026-08-19 rather than restart the prediction
problem (would resurrect the machinery this whole task removed — P2-3 explicit
trigger) or block the PR on a fine-grained-PAT rollout / ruleset expansion.
If (1) changes shape (personal repo appears, ruleset weakens) the mitigation
is option-alpha (a scope-restricted ``MINDWIRE_GITHUB_TOKEN``). If (2) needs
to shrink for a specific repo, add a branch-pattern ruleset covering the
protected refs; neither mitigation belongs in this file.

**Ruleset endpoint choice — measured 2026-08-19, pinned by tests below.**
GitHub exposes two endpoints for a ruleset detail:

* ``GET /repos/{owner}/{repo}/rulesets/{id}`` — ``X-Accepted-Oauth-Scopes: repo``
* ``GET /orgs/{org}/rulesets/{id}`` — ``X-Accepted-Oauth-Scopes: admin:org``

The loop's token (R-1, msg-1269 §2) is a classic OAuth PAT with scopes
``gist, read:org, repo, workflow`` — it does NOT hold ``admin:org``, so the
``orgs/`` endpoint returns HTTP 404. However, the ``repos/`` endpoint
**returns org-source rulesets too** (verified against ``guard-default-branch``
id=21017016 on ``spirrow-mindwire`` and ``spirrow-voxelworld``, both HTTP 200
with ``source_type: "Organization"`` and the correct
``current_user_can_bypass`` field for the calling identity). So P1 uses the
``repos/`` endpoint for every ruleset regardless of ``ruleset_source_type``.

Routing by ``ruleset_source_type`` to the ``orgs/`` endpoint would break the
daemon today (every P1 call would 404 on missing ``admin:org``). If GitHub
tightens the ``repos/`` endpoint later to reject org-source rulesets, P1
already fails closed at ``test_n1_ruleset_endpoint_unreachable_halts`` — the
right response would be a token upgrade (grant ``admin:org`` and route by
source_type), which is a Tier-C operation outside this file's scope. The
``ruleset_source_type`` value is surfaced in log lines and error messages so
the operator can distinguish an org-source vs repo-source failure without
re-tracing the code.

Test-injection: every I/O boundary (``git remote``, ``git config``, ``gh api``) is a
:class:`Callable` parameter with a subprocess-based default. Tests pass fakes;
the daemon uses the defaults.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

_SPIRROWGAMES_URL_PREFIX = "https://github.com/SpirrowGames/"

# Owner/repo extraction from an HTTPS remote URL. We accept the SpirrowGames
# prefix only (P2 has already vetoed anything else), and tolerate the trailing
# ``.git`` and/or trailing slash. A non-HTTPS URL (ssh, git://) does not match
# and P2 has already rejected it too.
_SPIRROWGAMES_REPO_RE = re.compile(
    r"^https://github\.com/(?P<owner>SpirrowGames)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?$"
)

_REQUIRED_RULE_TYPES = frozenset({"deletion", "non_fast_forward", "pull_request"})

# --------------------------------------------------------------------------- #
# Transient GitHub API failures (T-preflight-transient-gh-failure-quarantines-threads,
# design v3.2: Bohr msg-9200 / msg-9202 / msg-9204 / msg-9206 / msg-9208, go Einstein).
#
# P1 stays fail-closed: when it cannot confirm protection the role is never started. What
# changed is WHERE an unconfirmed run lands. A transient failure (TLS / EOF / 5xx / 429 /
# rate-limit 403 / timeout) is retried here a few times inside one shared deadline; if the
# protection is still unconfirmed the run ends with PreflightDeferredError (exit
# PREFLIGHT_DEFERRED_EXIT_CODE), which the sweep treats like the git-sync deferral (no
# quarantine, existing retry-pending untouched, launch reverted) instead of exit 1. Anything
# not positively recognised as transient stays a terminal PreflightError.
# --------------------------------------------------------------------------- #

# The next free daemon exit code: 1 crash, 2 environment terminal, 3 stand-down, 4 stall, 5/6/7
# wall-clock budget, 8 dirty clone, 9 git-sync deferred, 10 secrets stop. The sweep wrapper
# mirrors it as $PreflightDeferredExitCode (a pytest pins the two).
PREFLIGHT_DEFERRED_EXIT_CODE = 11

# stdout sentinel of the one JSON row ``loop_runner.main`` prints before exiting 11. The
# wrapper reads it only to key and enrich its notification; the do-not-quarantine decision
# rides on the exit code alone.
PREFLIGHT_DEFERRED_PAYLOAD_PREFIX = "MINDWIRE_PREFLIGHT_DEFERRED_PAYLOAD "

# T-preflight-failure-counts-toward-stall (design v3, Bohr msg-9812, go Einstein): a preflight
# that REFUSED the run (a terminal PreflightError from P0/P1/P2/P3, or an unexpected exception
# wrapped by loop_runner._preflight) used to end with exit 1, which the sweep counts as a launch
# (launches_same_head) and as a thread failure (retry -> quarantine) although the role was never
# spawned. It now ends with this dedicated code; the sweep mirrors it as
# $PreflightRefusedExitCode (a pytest pins the two), reverts the LAUNCH, leaves retry-pending
# alone, and notifies per candidate. Fail-closed is unchanged: the role is still never started.
PREFLIGHT_REFUSED_EXIT_CODE = 13

# stdout sentinel of the one JSON row ``loop_runner.main`` prints before exiting 13:
# ``{"check": "P0"|"P1"|"P2"|"P3"|"unexpected", "detail": <capped message>}``. The wrapper reads
# it only for the notification; the do-not-count decision rides on the exit code alone.
PREFLIGHT_REFUSED_PAYLOAD_PREFIX = "MINDWIRE_PREFLIGHT_REFUSED_PAYLOAD "

# stdout sentinel printed right after the preflight passed (design v2 D-5b). The wrapper ends
# a repo's deferral episode when it sees this line, whatever the run's exit code: a role that
# fails AFTER a passing preflight still proves the API answered.
PREFLIGHT_OK_PREFIX = "MINDWIRE_PREFLIGHT_OK "

# One deadline shared by every P1 API call and every wait (design v3 D-2''). Each call's
# timeout is cut down to what is left, so P1 ends within this plus the time to reap one gh
# process, whatever the number of endpoints or remotes.
PREFLIGHT_DEADLINE_S = 150.0
# Per-call ceiling (design v1 D-1): before it, a hung ``gh`` waited for the hard run budget.
PREFLIGHT_CALL_TIMEOUT_S = 30.0
# At most 4 tries of one endpoint, transient failures only; waits 2s -> 5s -> 10s (D-2).
PREFLIGHT_MAX_ATTEMPTS = 4
PREFLIGHT_RETRY_DELAYS_S: tuple[float, ...] = (2.0, 5.0, 10.0)
# gh's stderr is carried into every P1 error text, capped (D-2).
PREFLIGHT_STDERR_CAP = 500

_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")
# Transport failures that never got an HTTP status. Matched case-insensitively against gh's
# stderr. Real samples from this host: ``schannel: failed to receive handshake`` and
# ``unexpected EOF`` (msg-9198).
_TRANSIENT_NETWORK_MARKERS = (
    "schannel",
    "unexpected eof",
    "tls handshake",
    "connection reset",
    "connection refused",
    "i/o timeout",
    "no such host",
    "dial tcp",
)

FailureKind = Literal["transient", "terminal"]


_JSON_STATUS_RE = re.compile(r'"status"\s*:\s*"?(\d{3})"?')


def classify_gh_output(stderr: str, stdout: str) -> tuple[FailureKind, str]:
    """Classify a failed ``gh api`` call from both of its streams (design v3 D-3').

    Returns ``(kind, basis)``; ``basis`` names what decided it. The order is fixed, so a status
    string on one stream can never overturn a known diagnosis on the other (no concatenation):

    1. stderr is non-empty → stderr ALONE decides (:func:`classify_gh_failure`, unchanged: an
       HTTP status or transport marker is classified, anything else unknown stays terminal).
    2. stderr is empty → read stdout, where gh prints the HTTP error body: a JSON ``"status"``
       of 5xx / 429 is transient, any other status is terminal.
    3. stderr is empty and stdout has no status → transient, basis ``"unclassified"``: retried
       within P1's deadline, then deferred (exit 11). The role is never started either way, so
       this never leans toward "start while unconfirmed" (msg-1267 §4).
    """
    err = stderr or ""
    if err.strip():
        return classify_gh_failure(err), "stderr"
    m = _JSON_STATUS_RE.search(stdout or "")
    if m is not None:
        status = int(m.group(1))
        if status >= 500 or status == 429:
            return "transient", "stdout"
        return "terminal", "stdout"
    return "transient", "unclassified"


def classify_gh_failure(stderr: str) -> FailureKind:
    """Classify one failed ``gh api`` call by its stderr (design v1 D-1).

    Transient only when positively recognised: HTTP 5xx / 429, an HTTP 403 that names a rate
    limit, or — with no HTTP status at all — one of the transport markers above. Everything
    else (401, any other 403, 404, 422, an unrecognised message) is terminal, so an unknown
    failure keeps today's fail-closed exit 1.
    """
    text = stderr or ""
    low = text.lower()
    m = _HTTP_STATUS_RE.search(text)
    if m is not None:
        status = int(m.group(1))
        if status >= 500 or status == 429:
            return "transient"
        if status == 403 and "rate limit" in low:
            return "transient"
        return "terminal"
    if any(marker in low for marker in _TRANSIENT_NETWORK_MARKERS):
        return "transient"
    return "terminal"


def _cap(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= PREFLIGHT_STDERR_CAP:
        return text
    return text[:PREFLIGHT_STDERR_CAP] + "…"


_STREAM_HEAD_CAP = 200


def _cap_head(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _STREAM_HEAD_CAP else text[:_STREAM_HEAD_CAP] + "…"


def _classify_exception(exc: BaseException, timeout_s: float) -> tuple[FailureKind, str, str]:
    """Map whatever the api caller raised to ``(kind, capped detail, basis)``.

    ``basis`` is ``"unclassified"`` only for a gh failure with an empty stderr and no status on
    stdout (D-3' rule 3); the fetcher reports such an endpoint as deferred with that reason."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "transient", f"gh api timed out after {timeout_s:.1f}s", "timeout"
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        stdout = exc.output if isinstance(exc.output, str) else ""
        kind, basis = classify_gh_output(stderr, stdout)
        if stderr.strip():
            return kind, _cap(stderr), basis
        # D-3': "returned non-zero exit status 1" alone does not say why (msg-9782 §1), so the
        # detail names the exit code, what decided the verdict and the head of stdout.
        head = _cap_head(stdout) or "<empty>"
        detail = f"gh exit={exc.returncode} ({basis}); stderr=<empty>; stdout={head}"
        return kind, _cap(detail), basis
    if isinstance(exc, ValueError):
        # json.JSONDecodeError: gh exited 0 but the body is not JSON — terminal (D-1).
        return "terminal", _cap(f"response was not JSON: {exc}"), "json"
    return "terminal", _cap(str(exc)), "other"


PreflightCheck = Literal["P0", "P1", "P2", "P3", "P4", "unexpected", "config"]
"""Which pre-spawn check refused the run (T-preflight-failure-counts-toward-stall D-1).

``"config"`` is the D-2' inventory's finding: a daemon configuration error (``load_settings``,
``validate_budgets``, ``build_conductor``'s ``SystemExit``) also ends the run before any role is
spawned, and used to reach the sweep as exit 1 (counted toward ``launches_same_head`` and retry ->
quarantine) exactly like a preflight refusal did. It now takes the same exit 13."""


class PreflightError(SystemExit):
    """Halt the daemon: a composition-root precondition failed.

    Subclasses :class:`SystemExit` so an uncaught raise reaches the daemon's
    process boundary and is reported by the launcher (Task Scheduler / systemd
    log). The message text is the *reason* — that string is the only thing
    the operator sees before the daemon exits.

    ``check`` names the check that refused: every raise site in this module fills it, and
    ``"unexpected"`` is ``loop_runner._preflight``'s wrap of anything else. ``loop_runner.main``
    maps this error to :data:`PREFLIGHT_REFUSED_EXIT_CODE` with one
    ``MINDWIRE_PREFLIGHT_REFUSED_PAYLOAD`` row, so the sweep can tell "the role never started"
    from a role that ran and failed (T-preflight-failure-counts-toward-stall D-1'').
    """

    def __init__(self, message: str, *, check: PreflightCheck = "unexpected") -> None:
        super().__init__(message)
        self.check: PreflightCheck = check
        self.detail = message

    def payload(self) -> dict[str, object]:
        return {"check": self.check, "detail": _cap_detail(self.detail)}


# The refusal detail carried in the payload row: long enough to name the cause, short enough for
# one notification (P1 bullets can run to several hundred characters per repo).
PREFLIGHT_REFUSED_DETAIL_CAP = 1500


def _cap_detail(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= PREFLIGHT_REFUSED_DETAIL_CAP:
        return text
    return text[:PREFLIGHT_REFUSED_DETAIL_CAP] + "…"


def emit_preflight_refused_payload(exc: PreflightError) -> None:
    """Print the one ``MINDWIRE_PREFLIGHT_REFUSED_PAYLOAD <json>`` row the sweep parses."""
    sys.stdout.write(f"{PREFLIGHT_REFUSED_PAYLOAD_PREFIX}{json.dumps(exc.payload())}\n")
    sys.stdout.flush()


class PreflightDeferredError(Exception):
    """P1 could not confirm protection because GitHub was transiently unreachable.

    Deliberately NOT a :class:`PreflightError` / :class:`SystemExit`: ``loop_runner.main``
    maps it to :data:`PREFLIGHT_DEFERRED_EXIT_CODE`, which the sweep treats as "this run did
    not happen" (launch reverted, no quarantine, existing retry-pending untouched). The role
    is still never started — fail-closed is unchanged, only the bookkeeping differs.
    """

    def __init__(
        self,
        *,
        owner: str,
        repo: str,
        endpoint: str,
        attempts: int,
        last_stderr: str,
        reason: str,
        checked: list[str],
        unchecked: list[str],
    ) -> None:
        self.owner = owner
        self.repo = repo
        self.endpoint = endpoint
        self.attempts = attempts
        self.last_stderr = last_stderr
        self.reason = reason
        self.checked = list(checked)
        self.unchecked = list(unchecked)
        super().__init__(
            f"preflight P1 deferred ({reason}): could not confirm server-side protection of "
            f"{owner}/{repo} — {endpoint} unresolved; {attempts} API attempt(s) in total; "
            f"unchecked={self.unchecked}; last error: {last_stderr}. The role is NOT started "
            f"(fail-closed, msg-1267 §4); the next tick checks again."
        )

    def payload(self) -> dict[str, object]:
        return {
            "owner": self.owner,
            "repo": self.repo,
            "endpoint": self.endpoint,
            "attempts": self.attempts,
            "last_stderr": self.last_stderr,
            "reason": self.reason,
            "checked": self.checked,
            "unchecked": self.unchecked,
        }


def emit_preflight_deferred_payload(exc: PreflightDeferredError) -> None:
    """Print the one ``MINDWIRE_PREFLIGHT_DEFERRED_PAYLOAD <json>`` row the sweep parses."""
    sys.stdout.write(f"{PREFLIGHT_DEFERRED_PAYLOAD_PREFIX}{json.dumps(exc.payload())}\n")
    sys.stdout.flush()


def emit_preflight_ok(repos: list[str]) -> None:
    """Print the ``MINDWIRE_PREFLIGHT_OK <json>`` row (design v2 D-5b)."""
    sys.stdout.write(f"{PREFLIGHT_OK_PREFIX}{json.dumps({'repos': list(repos)})}\n")
    sys.stdout.flush()


ApiCaller = Callable[[str, float], Any]
"""``gh api <endpoint>`` with a timeout in seconds → parsed JSON. Injectable for tests.

Failures are raised, not returned: :class:`subprocess.TimeoutExpired`, and a
:class:`subprocess.CalledProcessError` whose stderr :func:`classify_gh_failure` recognises,
are transient; anything else is terminal."""

Clock = Callable[[], float]
"""Monotonic clock in seconds. Injectable for tests (default :func:`time.monotonic`)."""

Sleep = Callable[[float], None]
"""Blocking wait in seconds. Injectable for tests (default :func:`time.sleep`)."""

RemoteReader = Callable[[Path], list[tuple[str, str]]]
"""``git -C repo remote -v`` → ``[(remote_name, url), ...]``. Injectable for tests."""

HooksPathReader = Callable[[Path], str | None]
"""``git -C repo config --get --path core.hooksPath`` → the effective value, or
``None`` when it is unset. Any other failure raises (P3 turns that into a
fail-closed :class:`PreflightError`). Injectable for tests, same shape as
:data:`RemoteReader`."""

GitToplevel = Callable[[Path], Path | None]
"""``git -C path rev-parse --show-toplevel`` → resolved toplevel Path, or None
if the path is not inside any git working tree / git is unavailable / the path
does not exist. Injectable for tests. Used by P0 to catch the subdirectory
bypass (msg-1296 naysayer finding): if ``repo_dir`` is nested inside
``daemon_root``'s git tree without its own ``.git``, git commands executed in
``repo_dir`` walk upward and find the daemon's ``.git`` — literal path
inequality is not sufficient to prove the two clones are actually separate."""


def preflight_gate(
    repo_dir: Path,
    *,
    daemon_root: Path | None = None,
    api_caller: ApiCaller | None = None,
    remote_reader: RemoteReader | None = None,
    git_toplevel: GitToplevel | None = None,
    hooks_path_reader: HooksPathReader | None = None,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
    deadline_s: float = PREFLIGHT_DEADLINE_S,
) -> list[str]:
    """Enforce P0/P3/P2/P1. Raise :class:`PreflightError` on any failure.

    Returns the ``owner/repo`` slugs P1 confirmed, for the ``MINDWIRE_PREFLIGHT_OK`` row.

    P1's API calls share one monotonic deadline (``deadline_s`` from entry, design v3 D-2''):
    when protection could not be confirmed only because GitHub was transiently unreachable or
    the deadline ran out, and no terminal problem is established, this raises
    :class:`PreflightDeferredError` instead (exit 11 — the role is still not started).

    ``daemon_root`` defaults to :func:`Path.cwd`. The composition root invokes
    this once per daemon start; there is no per-turn re-check and no cache —
    a subsequent daemon run pays the same 1 API call before it acts. Failure
    to reach the API is fail-closed (msg-1267 §4).

    What this call guarantees, precisely (msg-1274 §1):

    * At this instant, ``repo_dir/.git/config`` lists only remotes under
      ``https://github.com/SpirrowGames/`` (P2 snapshot), and each of those
      repos has ``guard-default-branch`` active with the loop's identity
      unable to bypass (P1).

    What this call does NOT guarantee:

    * That a subsequent ``git remote add`` / ``git remote set-url`` / raw
      ``git push https://…`` inside a session cannot send commits to a
      different repo. The P2-2 requirement from msg-1270 (dynamic destination
      coverage) is not implemented; the exposure was accepted on 2026-08-19
      (msg-1274 §1) rather than resurrect the branch-prediction machinery.
    * That a native push to a **non-default branch on an org-internal repo**
      (``release/*``, ``production``, ``gh-pages``, etc.) is blocked — the
      allow-list no longer restricts push branches, and the
      ``guard-default-branch`` GitHub ruleset covers only ``~DEFAULT_BRANCH``.
      The loop CAN push (and force-push) to those branches through the
      legitimate origin remote; the design intent (msg-1265 §5 I-1) scopes
      the server guarantee to ``main``. See the module docstring "the
      residual exposure has TWO distinct shapes" block for the msg-1296
      correction of an earlier phrasing that named only the first shape.
    * That a ``main`` merge via ``gh pr merge`` is blocked here — that
      guarantee lives in the allow-list's ``git.merge_to_main`` forbidden
      route, not in this preflight.
    """
    daemon_root = daemon_root or Path.cwd()
    api = api_caller or _default_api_caller
    remotes_of = remote_reader or _default_remote_reader
    toplevel_of = git_toplevel or _default_git_toplevel
    hooks_path_of = hooks_path_reader or _default_hooks_path_reader
    now = clock or time.monotonic
    # The deadline is fixed once, at entry (D-2''). P0/P3/P2 are local git reads only.
    fetcher = _P1Fetcher(api, deadline=now() + deadline_s, clock=now, sleep=sleep or time.sleep)

    _p0_daemon_checkout_separated(repo_dir, daemon_root, toplevel_of)
    _p3_secret_guard_armed(repo_dir, hooks_path_of, toplevel_of)
    remotes = _p2_remote_urls_under_spirrowgames(repo_dir, remotes_of)
    repos = _p1_default_branch_protected(remotes, fetcher)
    logger.info(
        "preflight ok (start-time snapshot; no per-turn re-check for dynamic "
        "remotes / URL-direct pushes — msg-1274 §1): "
        "repo_dir=%s daemon_root=%s remotes=%d",
        repo_dir,
        daemon_root,
        len(remotes),
    )
    return repos


# --------------------------------------------------------------------------- #
# P0 — daemon checkout separation
# --------------------------------------------------------------------------- #


def _p0_daemon_checkout_separated(
    repo_dir: Path, daemon_root: Path, git_toplevel: GitToplevel
) -> None:
    r = repo_dir.resolve()
    d = daemon_root.resolve()
    if r == d:
        raise PreflightError(
            f"preflight P0 failed: implementer's repo_dir ({r}) is the daemon's own "
            f"checkout ({d}). The captive-clone assumption (§7 of "
            f"T-drop-branch-prediction-from-allowlist) requires them to be distinct — a "
            f"chained `git checkout main && git reset --hard` in the loop's target repo "
            f"burns a throwaway clone (reflog restores), but the same in the daemon's "
            f"own checkout is a self-inflicted wound the loop cannot recover from. "
            f"Point [loop].repo_dir at a dedicated clone (the current production shape: "
            f"C:/workspace/sandbox/<project>-impl).",
            check="P0",
        )
    # msg-1296 naysayer follow-up: literal path inequality is not enough. If
    # repo_dir is nested inside daemon_root's git tree without its own .git,
    # `git -C repo_dir <cmd>` walks up and finds daemon's .git — a
    # `git reset --hard` or `git clean -fdx` there rewrites the daemon's own
    # code. Compare the resolved git toplevels so a subdirectory that shares
    # the daemon's .git still fails P0.
    #
    # We ONLY halt when both toplevels are non-None AND equal. Non-None means
    # git could actually resolve a toplevel for that path; None means either
    # git is unavailable, the path is not in any git tree, or the path does
    # not exist. If repo_dir has no toplevel at all, no walk-up is possible
    # (git in repo_dir would just error), so the shared-.git concern does not
    # apply — safe to let P1/P2 catch the "not a git repo" case in their own
    # error messages instead.
    r_top = git_toplevel(repo_dir)
    d_top = git_toplevel(daemon_root)
    if r_top is not None and d_top is not None and r_top == d_top:
        raise PreflightError(
            f"preflight P0 failed: implementer's repo_dir ({r}) and daemon's "
            f"checkout ({d}) are different directories but resolve to the SAME "
            f"git toplevel ({r_top}). Because repo_dir has no .git of its own, "
            f"git commands executed there walk upward and find the daemon's "
            f".git — a `git reset --hard` or `git clean -fdx` in the loop's "
            f"target repo would rewrite the daemon's own code. Literal path "
            f"inequality is not a sufficient boundary; the shared git tree is. "
            f"Point [loop].repo_dir at a directory that has its own `.git` "
            f"(the current production shape: C:/workspace/sandbox/<project>-impl "
            f"is a distinct git clone, not a subdirectory of the daemon's tree).",
            check="P0",
        )


# --------------------------------------------------------------------------- #
# P3 — the secret guard (pre-commit) is armed in repo_dir
# --------------------------------------------------------------------------- #

_P3_REQUIRED_HOOK = "pre-commit"

_P3_REMEDY = (
    "Arm this clone by running the secret guard's install_githooks.sh against it, "
    "naming the clone explicitly (not --all), so core.hooksPath points at the existing "
    "guard hooks directory; do not create a new hooks directory "
    "(T-secret-guard-unarmed-in-every-implementer-clone msg-2864 §6 R-1)."
)

_P3_PRE_PUSH_HOOK = "pre-push"

_P3_PRE_PUSH_MARKER = "# mindwire-guard: non-ff-expect v1"
"""The marker line the spirrow-docs ``githooks/pre-push`` force-push guard carries.

Matched as a whole line (``str.splitlines`` drops CR/LF), not as a substring."""

_P3_PRE_PUSH_REMEDY = (
    "The hooks directory is most likely a spirrow-docs checkout older than the "
    "force-push guard (spirrow-docs#44): run `git pull --ff-only` in that hooks "
    "checkout and check again "
    "(T-force-push-silently-overwrites-with-no-fail-loud-boundary §4″). Do not remove "
    "or bypass the hook to get past this check."
)


def _p3_hook_runnable(hook: Path, first_line: str, *, windows: bool) -> bool:
    """Whether git would run ``hook``: POSIX → exec bit; Windows → ``#!`` first line.

    Git for Windows does not consult an exec bit (there is none to read) and
    refuses to spawn a hook whose first line is not a shebang — measured on
    2.54.0.windows.1: ``cannot spawn …/pre-push: Exec format error``.
    """
    if windows:
        return first_line.startswith("#!")
    return os.access(hook, os.X_OK)


def _p3_force_push_guard_armed(
    repo_dir: Path, value: str, hooks_dir: Path, *, windows: bool | None = None
) -> None:
    """Assert ``hooks_dir/pre-push`` is the force-push guard and git can run it."""
    if windows is None:
        windows = os.name == "nt"
    hook = hooks_dir / _P3_PRE_PUSH_HOOK
    where = f"core.hooksPath for {repo_dir} is {value!r} but {hook}"
    if not hook.is_file():
        raise PreflightError(
            f"preflight P3 failed: {where} is not a regular file, so the force-push "
            f"guard is not armed. {_P3_PRE_PUSH_REMEDY}",
            check="P3",
        )
    try:
        lines = hook.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise PreflightError(
            f"preflight P3 failed: {where} could not be read ({exc}); an unreadable "
            f"guard is treated as unarmed (fail-closed). {_P3_PRE_PUSH_REMEDY}",
            check="P3",
        ) from exc
    if _P3_PRE_PUSH_MARKER not in lines:
        raise PreflightError(
            f"preflight P3 failed: {where} has no line {_P3_PRE_PUSH_MARKER!r}, so it is "
            f"not the force-push guard (an LFS-only pre-push lets a non-fast-forward "
            f"push overwrite a remote head silently). {_P3_PRE_PUSH_REMEDY}",
            check="P3",
        )
    first = lines[0] if lines else ""
    if not _p3_hook_runnable(hook, first, windows=windows):
        how = "its first line is not a #! shebang" if windows else "it is not executable"
        raise PreflightError(
            f"preflight P3 failed: {where} carries the guard marker but {how}, so git "
            f"would not run it and the force-push guard is not armed. "
            f"{_P3_PRE_PUSH_REMEDY}",
            check="P3",
        )


def _p3_secret_guard_armed(
    repo_dir: Path, hooks_path_reader: HooksPathReader, git_toplevel: GitToplevel
) -> None:
    try:
        raw = hooks_path_reader(repo_dir)
    except Exception as exc:
        raise PreflightError(
            f"preflight P3 failed: could not read core.hooksPath for {repo_dir}: {exc}. "
            f"An unreadable arming state is treated as unarmed (fail-closed). {_P3_REMEDY}",
            check="P3",
        ) from exc
    value = (raw or "").strip()
    if not value:
        raise PreflightError(
            f"preflight P3 failed: {repo_dir} has no core.hooksPath set, so the "
            f"{_P3_REQUIRED_HOOK} secret guard is not armed and a commit of a real infra "
            f"value in this clone would go through unchecked. {_P3_REMEDY}",
            check="P3",
        )
    hooks_dir = Path(value)
    if not hooks_dir.is_absolute():
        # git runs hooks from the working tree's toplevel, so a relative
        # core.hooksPath is relative to that, not to whatever repo_dir names.
        top = git_toplevel(repo_dir)
        if top is None:
            raise PreflightError(
                f"preflight P3 failed: core.hooksPath for {repo_dir} is relative "
                f"({value!r}) and the repo's toplevel could not be resolved to anchor it. "
                f"Fail-closed. {_P3_REMEDY}",
                check="P3",
            )
        hooks_dir = top / hooks_dir
    hook = hooks_dir / _P3_REQUIRED_HOOK
    # Asserted by name, not by directory existence: the shared hooks dir also
    # holds git-lfs's pre-push / post-* hooks (msg-5342 §3(a)).
    if not hook.is_file():
        raise PreflightError(
            f"preflight P3 failed: core.hooksPath for {repo_dir} is {value!r} but {hook} "
            f"is not a regular file, so the {_P3_REQUIRED_HOOK} secret guard is not armed "
            f"(a hooks directory holding only other hooks, or a directory named "
            f"{_P3_REQUIRED_HOOK}, does not count). {_P3_REMEDY}",
            check="P3",
        )
    _p3_force_push_guard_armed(repo_dir, value, hooks_dir)


# --------------------------------------------------------------------------- #
# P2 — every remote URL under https://github.com/SpirrowGames/
# --------------------------------------------------------------------------- #


def _p2_remote_urls_under_spirrowgames(
    repo_dir: Path, remote_reader: RemoteReader
) -> list[tuple[str, str]]:
    try:
        remotes = remote_reader(repo_dir)
    except Exception as exc:
        raise PreflightError(
            f"preflight P2 failed: could not read remotes for {repo_dir}: {exc}. "
            f"P2-2 (msg-1270): unresolved destination → deny.",
            check="P2",
        ) from exc
    if not remotes:
        raise PreflightError(
            f"preflight P2 failed: {repo_dir} has no remotes configured. The GitHub org "
            f"ruleset can only protect a repo whose remote URL is under "
            f"{_SPIRROWGAMES_URL_PREFIX} — an empty remote list means nothing to check, "
            f"and P2-2 (msg-1270) forbids assuming.",
            check="P2",
        )
    offenders = [(n, u) for n, u in remotes if not u.startswith(_SPIRROWGAMES_URL_PREFIX)]
    if offenders:
        raise PreflightError(
            f"preflight P2 failed: {repo_dir} has remotes NOT under "
            f"{_SPIRROWGAMES_URL_PREFIX}: {offenders}. "
            f"(Tier-C decide 2026-08-19 msg-1270 option β: push-boundary check by URL, "
            f"not by credential scope; positive assertion (P2-1), not a deny-list.)",
            check="P2",
        )
    return remotes


# --------------------------------------------------------------------------- #
# P1 — default-branch server-side protection with bypass=never
# --------------------------------------------------------------------------- #


@dataclass
class _Fetched:
    """The outcome of one P1 endpoint after retries.

    ``ok`` carries the parsed body in ``value``; ``terminal`` and ``undetermined`` carry a
    capped ``detail``. ``undetermined`` means "not confirmed because GitHub was transiently
    unreachable" (``reason='transient'``: the attempts ran out) or because the shared deadline
    came first (``reason='deadline'``, including an endpoint never called at all).
    """

    kind: Literal["ok", "terminal", "undetermined"]
    endpoint: str
    value: Any = None
    detail: str = ""
    reason: str = ""


@dataclass
class _Undetermined:
    owner: str
    repo: str
    endpoint: str
    reason: str


class _P1Fetcher:
    """Every P1 API call goes through here: one shared deadline, transient-only retries.

    Design v3 D-2'': the deadline is checked before EVERY call (first tries included) and
    before every wait, and each call's timeout is ``min(PREFLIGHT_CALL_TIMEOUT_S, remaining)``.
    A terminal failure is never retried. Results are returned, not raised, so the caller can
    aggregate them with the D-3 rules (an unconfirmed provider is not a confirmed problem).
    """

    def __init__(self, api: ApiCaller, *, deadline: float, clock: Clock, sleep: Sleep) -> None:
        self._api = api
        self._deadline = deadline
        self._clock = clock
        self._sleep = sleep
        self.attempts_total = 0
        self.checked: list[str] = []
        self.unchecked: list[str] = []
        self.last_detail = ""

    def fetch(self, endpoint: str) -> _Fetched:
        attempt = 0
        last = ""
        # D-3': true while every failure of this endpoint was an unclassified empty-stderr one, so
        # the deferral says so (reason "unclassified") instead of claiming a known transient cause.
        only_unclassified = True
        while True:
            remaining = self._deadline - self._clock()
            if remaining <= 0:
                return self._undetermined(endpoint, "deadline", last or "deadline reached")
            timeout_s = min(PREFLIGHT_CALL_TIMEOUT_S, remaining)
            attempt += 1
            self.attempts_total += 1
            try:
                value = self._api(endpoint, timeout_s)
            except Exception as exc:
                kind, detail, basis = _classify_exception(exc, timeout_s)
                self.last_detail = detail
                if kind == "terminal":
                    return _Fetched("terminal", endpoint, detail=detail)
                last = detail
                only_unclassified = only_unclassified and basis == "unclassified"
                if attempt >= PREFLIGHT_MAX_ATTEMPTS:
                    why = "unclassified" if only_unclassified else "transient"
                    return self._undetermined(endpoint, why, detail)
                delay = PREFLIGHT_RETRY_DELAYS_S[attempt - 1]
                if self._clock() + delay >= self._deadline:
                    return self._undetermined(endpoint, "deadline", detail)
                logger.info(
                    "preflight P1: transient failure on %s (attempt %d/%d), retrying in %.0fs: %s",
                    endpoint,
                    attempt,
                    PREFLIGHT_MAX_ATTEMPTS,
                    delay,
                    detail,
                )
                self._sleep(delay)
                continue
            self.checked.append(endpoint)
            return _Fetched("ok", endpoint, value=value)

    def _undetermined(self, endpoint: str, reason: str, detail: str) -> _Fetched:
        self.unchecked.append(endpoint)
        return _Fetched("undetermined", endpoint, detail=detail, reason=reason)


@dataclass
class _RepoVerdict:
    """D-2''' aggregation result for one repo: confirmed problems vs. unconfirmed parts."""

    problems: list[str] = field(default_factory=list)
    undetermined: list[_Undetermined] = field(default_factory=list)


def _p1_default_branch_protected(remotes: list[tuple[str, str]], fetcher: _P1Fetcher) -> list[str]:
    """Run P1 on every repo the remotes name; return the confirmed ``owner/repo`` slugs.

    The verdict order is the same whether every endpoint was read or the deadline came first
    (design v3.1 D-2'''): (1) any CONFIRMED terminal problem, in any repo → PreflightError;
    (2) otherwise anything unconfirmed → PreflightDeferredError; (3) otherwise pass. A repo
    with confirmed problems raises as soon as it is evaluated (the verdict cannot change).
    """
    # Deduplicate: several named remotes may point at the same repo (fetch/push
    # split), and asking GitHub 4x for the same rules is only wasted quota.
    unique_repos: dict[tuple[str, str], str] = {}
    for name, url in remotes:
        m = _SPIRROWGAMES_REPO_RE.match(url)
        if not m:
            # P2 vetted the SpirrowGames prefix, but if the tail did not parse
            # into an owner/repo shape we cannot ask GitHub about it — fail-closed.
            raise PreflightError(
                f"preflight P1 failed: remote {name!r} URL {url!r} passed the "
                f"SpirrowGames prefix check but did not parse into an owner/repo. "
                f"Cannot query server-side protection without an addressable repo.",
                check="P1",
            )
        unique_repos[(m["owner"], m["repo"])] = name

    undetermined: list[_Undetermined] = []
    for (owner, repo), name in unique_repos.items():
        verdict = _p1_check_repo(owner, repo, name, fetcher)
        if verdict.problems:
            raise PreflightError("\n".join(verdict.problems), check="P1")
        undetermined.extend(verdict.undetermined)
    if undetermined:
        first = undetermined[0]
        if any(u.reason == "deadline" for u in undetermined):
            reason = "deadline"
        elif all(u.reason == "unclassified" for u in undetermined):
            reason = "unclassified"
        else:
            reason = "transient"
        raise PreflightDeferredError(
            owner=first.owner,
            repo=first.repo,
            endpoint=first.endpoint,
            attempts=fetcher.attempts_total,
            last_stderr=fetcher.last_detail,
            reason=reason,
            checked=fetcher.checked,
            unchecked=fetcher.unchecked,
        )
    return [f"{owner}/{repo}" for owner, repo in unique_repos]


def _p1_check_repo(owner: str, repo: str, remote_name: str, fetcher: _P1Fetcher) -> _RepoVerdict:
    """D-2''' for one repo. ``repos/{repo}`` and ``rules/branches/{b}`` have no substitute:
    a terminal failure of either is a confirmed problem (item 4), an unconfirmed one makes
    the whole repo unconfirmed (nothing after it can be read)."""
    out = _RepoVerdict()
    meta = fetcher.fetch(f"repos/{owner}/{repo}")
    if meta.kind == "undetermined":
        out.undetermined.append(_Undetermined(owner, repo, meta.endpoint, meta.reason))
        # The rules endpoint needs the default branch: it can never be called this run.
        fetcher.unchecked.append(f"repos/{owner}/{repo}/rules/branches/<default_branch>")
        return out
    if meta.kind == "terminal":
        out.problems.append(
            f"preflight P1 failed: could not fetch repos/{owner}/{repo}: {meta.detail}. "
            f"API unreachable / unauthorised → fail-closed (msg-1267 §4)."
        )
        return out
    body = meta.value
    default_branch = body.get("default_branch") if isinstance(body, dict) else None
    if not isinstance(default_branch, str) or not default_branch:
        out.problems.append(
            f"preflight P1 failed: repos/{owner}/{repo} did not return a default_branch "
            f"(got {default_branch!r})."
        )
        return out

    rules_res = fetcher.fetch(f"repos/{owner}/{repo}/rules/branches/{default_branch}")
    if rules_res.kind == "undetermined":
        out.undetermined.append(_Undetermined(owner, repo, rules_res.endpoint, rules_res.reason))
        return out
    if rules_res.kind == "terminal":
        out.problems.append(
            f"preflight P1 failed: could not fetch rules for {owner}/{repo}@"
            f"{default_branch}: {rules_res.detail}. Fail-closed (msg-1267 §4)."
        )
        return out
    rules = rules_res.value
    if not isinstance(rules, list):
        out.problems.append(
            f"preflight P1 failed: rules endpoint for {owner}/{repo}@{default_branch} "
            f"returned non-list {type(rules).__name__}."
        )
        return out
    return _p1_required_types_covered_by_unbypassable_rulesets(
        owner, repo, default_branch, remote_name, rules, fetcher
    )


def _p1_required_types_covered_by_unbypassable_rulesets(
    owner: str,
    repo: str,
    default_branch: str,
    remote_name: str,
    rules: list[dict[str, Any]],
    fetcher: _P1Fetcher,
) -> _RepoVerdict:
    """Enforce the P1 invariant on the effective-rules response.

    Returns the D-2''' verdict instead of raising (T-preflight-transient-gh-failure-
    quarantines-threads design v3.2): per required type, satisfied when ANY provider is
    ``ok``; a confirmed problem only when EVERY provider was read and is ``terminal`` (a
    provider whose ruleset fetch failed terminally — 404 etc. — is a ``terminal`` provider,
    item 4', not a problem on its own); otherwise unconfirmed. The caller raises.

    The invariant (msg-1265 §5 I-1): for the loop's identity, each required
    rule type on the default branch must be enforced by AT LEAST ONE ruleset
    that is unbypassable for that identity. This function couples the two
    halves of the check that used to be independent (msg-1291 naysayer
    finding):

    1. **Per-required-type provider search** — an earlier draft counted
       "required type present in the rules list" and "some ruleset on the
       branch is unbypassable" as separate conditions. That fails-open when
       a required rule is provided ONLY by Classic Branch Protection (the
       API returns those without a ``ruleset_id``): "present" was satisfied,
       but the classic-source rule was skipped when collecting rulesets to
       bypass-check, so bypass was never verified for it. It also
       over-denied: an unrelated bypassable ruleset on the branch (e.g.
       ``commit_message_pattern`` from a repo-local informational ruleset)
       halted the daemon even though no required rule depended on it. Fixed
       here by walking ``_REQUIRED_RULE_TYPES`` and, for each, finding the
       specific ruleset(s) providing it.

    2. **Verifiability rejection** — if a required rule type is provided
       only by rules lacking ``ruleset_id`` (Classic Branch Protection is
       the shape the naysayer named), we cannot verify its bypass status
       via the ``rulesets/{id}`` endpoint. Fail-closed (msg-1265 §5 I-3):
       the operator is told to migrate to a Repository/Organization
       Ruleset. We do NOT try to consult
       ``repos/{o}/{r}/branches/{b}/protection`` here — that endpoint has
       its own permission requirements and shape, and adding a second
       verification path would double the failure modes for no gain: the
       migration is the target state anyway (Repository Rulesets and Org
       Rulesets supersede Classic Branch Protection in GitHub's roadmap).

    3. **"At least one" not "all"** — GitHub layers rulesets, so if two
       rulesets both restrict the same operation, the ruleset with the
       stricter bypass wins at enforcement time. We only need to find ONE
       verifiable, unbypassable provider per required type. This also
       prevents over-deny when a strict ruleset coexists with a laxer one:
       the strict one satisfies the check, the lax one is not consulted.

    4. **Per-ruleset memoization** — msg-1305 naysayer finding. A single
       ruleset commonly provides multiple required rule types at once
       (the production ``guard-default-branch`` ruleset id=21017016
       provides all three: ``deletion`` / ``non_fast_forward`` /
       ``pull_request``). Without memoization, the outer loop over
       ``_REQUIRED_RULE_TYPES`` would call ``_ruleset_actively_enforces``
       — and therefore ``gh api repos/{o}/{r}/rulesets/{id}`` — up to
       three times for the same ``ruleset_id`` per repo per daemon
       start. The local ``evaluated`` dict caches the ``(ok, reason)``
       verdict per ``ruleset_id`` for the duration of one call to this
       function, cutting the redundant fetches to zero. The cache is
       intentionally NOT persisted across daemon starts (msg-1267 §4:
       "no cache" — a subsequent daemon run pays the same 1 API call
       before it acts, so a rule quietly disabled since the last run is
       caught on the next start).
    """
    # Group rules by type. Skip malformed entries defensively (a str type on
    # a non-string field would break `.get("type")` further down).
    by_type: dict[str, list[dict[str, Any]]] = {}
    for r in rules:
        if not isinstance(r, dict):
            continue
        rtype = r.get("type")
        if isinstance(rtype, str):
            by_type.setdefault(rtype, []).append(r)

    # Per-call ruleset verdict cache (msg-1305 naysayer follow-up). Keyed
    # by ruleset_id — source_type / source are provenance metadata that ride
    # along with the verdict only for error-message context; two rules with the
    # same ruleset_id necessarily have the same source metadata, so keying on
    # the id is sufficient. An unconfirmed verdict is cached too: within one
    # run a retry of the same ruleset would only spend the shared deadline again.
    evaluated: dict[int, tuple[str, str]] = {}

    out = _RepoVerdict()
    problems: list[str] = []
    for rtype in sorted(_REQUIRED_RULE_TYPES):
        providers = by_type.get(rtype, [])
        if not providers:
            problems.append(
                f"required rule type {rtype!r} is not present in the effective "
                f"rules for the default branch — the invariant that 'no push / "
                f"force-push / ref-deletion reaches main' relies on this rule"
            )
            continue

        # Split verifiable (has ruleset_id) from Classic-BP-shaped (no
        # ruleset_id). `.get("ruleset_id")` returns None for both "field
        # absent" and "field is null", covering both API shapes.
        verifiable = [p for p in providers if p.get("ruleset_id") is not None]
        if not verifiable:
            problems.append(
                f"required rule type {rtype!r} has {len(providers)} provider(s), "
                f"none of which carries a ruleset_id — the shape GitHub returns "
                f"for Classic Branch Protection. This endpoint cannot verify "
                f"their bypass status, so the loop identity might still hold "
                f"admin rights that override them. Migrate the protection for "
                f"this rule to a Repository Ruleset or an Organization Ruleset "
                f"with current_user_can_bypass=never — see the module docstring "
                f"'Ruleset endpoint choice' block for endpoint mechanics"
            )
            continue

        reasons: list[str] = []
        unconfirmed: list[_Undetermined] = []
        satisfied = False
        for p in verifiable:
            rs_id = p["ruleset_id"]
            source_type = p.get("ruleset_source_type")
            source = p.get("ruleset_source")
            cached = evaluated.get(rs_id)
            if cached is None:
                cached = _ruleset_actively_enforces(
                    owner, repo, rs_id, source_type, source, fetcher
                )
                evaluated[rs_id] = cached
            verdict, reason = cached
            if verdict == "ok":
                satisfied = True
                break
            if verdict == "undetermined":
                endpoint, _, why = reason.partition("\n")
                unconfirmed.append(_Undetermined(owner, repo, endpoint, why))
            else:
                reasons.append(reason)
        if satisfied:
            continue
        if unconfirmed:
            # D-3 / D-2''': no provider is ok and at least one could not be read — the type
            # is unconfirmed, whatever the providers that WERE read said.
            out.undetermined.extend(unconfirmed)
            continue
        provider_ids = sorted({p["ruleset_id"] for p in verifiable})
        problems.append(
            f"required rule type {rtype!r} has verifiable provider ruleset(s) "
            f"{provider_ids} but none is unbypassable for the loop identity. "
            f"Reasons: {reasons}"
        )

    if problems:
        # One bulleted PreflightError per repo; each bullet names a distinct
        # problem so the operator can see all of them at once instead of
        # fixing one and rediscovering the next on the next daemon start.
        bullets = "\n  - ".join(problems)
        out.problems.append(
            f"preflight P1 failed: {owner}/{repo}@{default_branch} "
            f"(remote {remote_name!r}) is not adequately server-protected:\n  - "
            f"{bullets}\n"
            f"GitHub server-side protection is what executes 'no push / "
            f"force-push / ref-deletion reaches main' after the local prediction "
            f"machinery was retired on 2026-08-19."
        )
    return out


def _ruleset_actively_enforces(
    owner: str,
    repo: str,
    ruleset_id: int,
    source_type: str | None,
    source: str | None,
    fetcher: _P1Fetcher,
) -> tuple[str, str]:
    """Check whether one ruleset actively protects the branch for this identity.

    Returns ``("ok", "")`` when BOTH invariants hold, ``("terminal", reason)`` when the
    ruleset is confirmed not to protect (non-active enforcement, bypassable, a body it cannot
    read, or a terminal fetch failure — 404 etc., design v3.2 item 4': a terminal provider,
    which the caller aggregates), and ``("undetermined", "<endpoint>\\n<reason>")`` when the
    fetch was transiently unavailable or the shared deadline came first:

    * ``enforcement == "active"`` — GitHub rulesets have three enforcement
      levels (``active`` / ``evaluate`` / ``disabled``). Only ``active``
      actually blocks pushes on the server. ``evaluate`` logs violations
      without blocking; ``disabled`` does nothing. The ``rules/branches/{b}``
      endpoint returns effective rules from BOTH ``active`` AND ``evaluate``
      rulesets, so "the rule shows up in effective rules" does NOT mean "the
      server will block". This check was added msg-1300 after the naysayer
      pointed out an ``evaluate``-mode ruleset would pass the earlier
      bypass-only check while providing no actual protection.

    * ``current_user_can_bypass == "never"`` — for the calling identity, the
      ruleset cannot be overridden. A ruleset with ``bypass="always"`` or
      ``"pull_requests"`` or the like is bypassable and does not enforce for
      us.

    The caller aggregates per-required-type — msg-1291 naysayer finding fixed
    the earlier one-shot ``raise`` shape, which halted on the first
    bypassable ruleset even when a strict ruleset on the same required type
    also existed.

    Always queries the repository endpoint
    (``repos/{owner}/{repo}/rulesets/{ruleset_id}``) regardless of
    ``source_type`` — the module docstring "Ruleset endpoint choice" block
    explains why (repo endpoint returns org-source rulesets under ``repo``
    scope; the ``orgs/`` endpoint would require ``admin:org`` which the loop
    token lacks). ``source_type`` and ``source`` come from the
    ``rules/branches/{b}`` response and are surfaced in the returned reason
    string so an operator can distinguish "the org guardrail is broken" from
    "a repo-local ruleset is misconfigured" without re-tracing the code.
    """
    origin = f"source_type={source_type!r} source={source!r}"
    res = fetcher.fetch(f"repos/{owner}/{repo}/rulesets/{ruleset_id}")
    if res.kind == "undetermined":
        return "undetermined", f"{res.endpoint}\n{res.reason}"
    if res.kind == "terminal":
        return "terminal", (
            f"could not fetch ruleset {ruleset_id} ({origin}): {res.detail}. "
            f"Fail-closed (msg-1267 §4). If GitHub has tightened the "
            f"repos/rulesets endpoint to reject Organization-source rulesets, "
            f"the mitigation is a token upgrade to include admin:org scope + "
            f"routing by source_type — see the module docstring 'Ruleset "
            f"endpoint choice' block."
        )
    rs = res.value
    if not isinstance(rs, dict):
        return "terminal", (
            f"ruleset {ruleset_id} ({origin}) response was not an object "
            f"(got {type(rs).__name__}); cannot verify enforcement/bypass."
        )
    enforcement = rs.get("enforcement")
    if enforcement != "active":
        return "terminal", (
            f"ruleset {ruleset_id} ({origin}) has enforcement={enforcement!r}; "
            f"required 'active'. An 'evaluate'-mode ruleset only logs "
            f"violations — the server does NOT block pushes — so the loop "
            f"identity would be free to force-push despite the rule appearing "
            f"in the effective-rules response (msg-1300 naysayer finding)."
        )
    bypass = rs.get("current_user_can_bypass")
    if bypass != "never":
        return "terminal", (
            f"ruleset {ruleset_id} ({origin}) has current_user_can_bypass="
            f"{bypass!r}; required 'never'. The loop's identity can bypass this "
            f"ruleset → the server-side protection it provides is unreliable "
            f"(msg-1265 §5 I-1: '執行者はサーバであってよい' → but only if the "
            f"server actually executes)."
        )
    return "ok", ""


# --------------------------------------------------------------------------- #
# P4 — the develop branch flow (T-enforce-develop-branch-flow-all-repos D2)
# --------------------------------------------------------------------------- #
#
# Design: Bohr msg-11656 §D2 (v0.1), Obj-1-4 / Obj-1-7 answered in msg-11658 (v0.2), unchanged
# through v0.8 (msg-11662 / 11664), S2 scope msg-11711, Einstein go msg-11870 / msg-11965.
#
# * P4a — develop exists on the remote, and the clone has ``refs/remotes/origin/develop``.
#   Whether develop exists is asked of the REMOTE (``git ls-remote --exit-code --heads origin
#   refs/heads/develop``), not read off the clone's tracking refs: a clone whose configured fetch
#   refspec names only ``main`` (``git clone --single-branch``) fetches successfully without
#   ever obtaining develop, and a tracking-ref check would then ask a human to create a branch
#   that exists (PR #693 gate round 1 Obj-2). When the remote has develop, the tracking ref is
#   fetched explicitly (``+refs/heads/develop:refs/remotes/origin/develop``), whatever the
#   refspec, because that clone ref is what gh guard D1 reads (``gh_develop_missing``). A develop
#   deleted on the remote is caught by the remote probe itself (Obj-1-7), so P4 no longer runs a
#   broad ``git fetch --prune origin`` first (PR #693 gate round 2 Obj-3: it only spent the
#   shared deadline). The probe and the explicit fetch are each capped by what remains of ONE
#   deadline fixed at entry, the same one P4b/P4c's API calls share, so together they cannot run
#   past it; an exhausted budget defers. A fetch or probe that FAILED is not evidence that
#   develop is missing (Obj-1-4): it defers the run as ``develop_check_unavailable`` (exit 11, no
#   "create develop" task, the next tick checks again). Only the remote answering "no such
#   branch" (ls-remote exit 2) refuses the run as ``develop_branch_missing`` (exit 13), with the
#   same "create develop" HUMAN-TASK text as D1.
# * P4b — the repository's default branch is ``main``.
# * P4c — no ruleset applies to ``develop`` (``rules/branches/develop`` is empty): a ruleset on
#   develop stops the loop merging there (docs/onboarding-a-project.md).
#
# A failing project's role is not started; other projects are not affected, because each run
# is one project's clone. P4 runs after :func:`preflight_gate` passed, from
# ``loop_runner._preflight``, and is a separate function so P0-P3's callers and their fixtures
# are unchanged. It re-reads ``repos/<o>/<r>`` for P4b (one more API call per run) rather than
# changing what ``preflight_gate`` returns.

DEVELOP_BRANCH = "develop"
REQUIRED_DEFAULT_BRANCH = "main"
DEVELOP_BRANCH_MISSING = "develop_branch_missing"
DEVELOP_CHECK_UNAVAILABLE = "develop_check_unavailable"
# The explicit fetch that refreshes ``origin/develop`` whatever the clone's configured refspec.
# MERGE-SELF's procedure (conductor.gate_records.MERGE_SELF_INSTRUCTION) fetches with the same
# refspec, so a single-branch clone P4 admits never merges against a stale develop
# (tests/test_preflight_p4_develop.py::
# test_real_git_single_branch_clone_refreshes_develop_after_preflight).
DEVELOP_TRACKING_REFSPEC = "+refs/heads/develop:refs/remotes/origin/develop"
# The cap for ONE git operation; each is further capped by what remains of the shared deadline.
P4_FETCH_TIMEOUT_S = 120.0

GitRunner = Callable[[Path, list[str], float], None]
"""Run ``git -C repo_dir <args>`` with a timeout; raise on a non-zero exit or a timeout."""

RemoteBranchProbe = Callable[[Path, str, float], bool]
"""Does ``origin`` of ``repo_dir`` have the branch? ``False`` only when the remote answered that it
has no such branch; any other failure (unreachable, auth, timeout) raises."""

RefReader = Callable[[Path, str], bool]
"""Does ``repo_dir`` hold the fully-qualified ref? ``False`` only when git says it is absent;
any other failure raises."""


def _develop_missing_text(owner_repo: str) -> str:
    return (
        f"{DEVELOP_BRANCH_MISSING}: preflight P4a failed: {owner_repo} has no `develop` branch "
        f"(`git ls-remote --heads origin refs/heads/develop` answered: no such branch). "
        f"The role is NOT started; do not fall back to main. "
        f"HUMAN-TASK: {owner_repo} に main の先端から develop を作る "
        f"(default branch は main のまま、develop を名指しする ruleset は作らない; "
        f"docs/branch-flow.md). The next fetch picks it up."
    )


def preflight_develop_flow(
    repo_dir: Path,
    *,
    api_caller: ApiCaller | None = None,
    remote_reader: RemoteReader | None = None,
    git_runner: GitRunner | None = None,
    ref_reader: RefReader | None = None,
    remote_branch_probe: RemoteBranchProbe | None = None,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
    deadline_s: float = PREFLIGHT_DEADLINE_S,
) -> None:
    """P4a/P4b/P4c. Raise :class:`PreflightError` (check P4, exit 13) on a confirmed
    violation, :class:`PreflightDeferredError` (exit 11) when it could not be confirmed.

    Pinned by tests/test_preflight_p4_develop.py.
    """
    api = api_caller or _default_api_caller
    remotes_of = remote_reader or _default_remote_reader
    run_git = git_runner or _default_git_runner
    has_ref = ref_reader or _default_ref_reader
    remote_has = remote_branch_probe or _default_remote_branch_probe
    now = clock or time.monotonic
    deadline = now() + deadline_s
    fetcher = _P1Fetcher(api, deadline=deadline, clock=now, sleep=sleep or time.sleep)

    repos: dict[tuple[str, str], None] = {}
    for _name, url in remotes_of(repo_dir):
        m = _SPIRROWGAMES_REPO_RE.match(url)
        if m:  # P2/P1 already refused any remote that does not parse
            repos[(m["owner"], m["repo"])] = None
    slug = ", ".join(f"{o}/{r}" for o, r in repos) or str(repo_dir)
    first_owner, first_repo = next(iter(repos), ("", str(repo_dir)))

    # P4a. The remote is the authority on whether develop exists; the clone's tracking ref is
    # then fetched explicitly, so a narrow fetch refspec cannot hide it.
    def _unavailable(endpoint: str, exc: BaseException) -> PreflightDeferredError:
        return PreflightDeferredError(
            owner=first_owner,
            repo=first_repo,
            endpoint=endpoint,
            attempts=1,
            last_stderr=_cap(str(exc) or type(exc).__name__),
            reason=DEVELOP_CHECK_UNAVAILABLE,
            checked=[],
            unchecked=["refs/remotes/origin/develop"],
        )

    def _git_timeout(endpoint: str) -> float:
        # PR #693 gate round 2 Obj-3: every git operation is capped by what is left of the ONE
        # shared deadline fixed at entry, so the operations together cannot run past it; an
        # exhausted budget defers like a failed fetch (never "develop is missing")
        # (tests/test_preflight_p4_develop.py::test_git_operations_share_the_deadline,
        # tests/test_preflight_p4_develop.py::test_exhausted_deadline_defers_before_the_fetch).
        remaining = deadline - now()
        if remaining <= 0:
            raise _unavailable(endpoint, TimeoutError("preflight shared deadline reached"))
        return min(P4_FETCH_TIMEOUT_S, remaining)

    probe_endpoint = "git ls-remote --heads origin refs/heads/develop"
    probe_timeout = _git_timeout(probe_endpoint)
    try:
        on_remote = remote_has(repo_dir, DEVELOP_BRANCH, probe_timeout)
    except Exception as exc:
        raise _unavailable(probe_endpoint, exc) from exc
    if not on_remote:
        raise PreflightError(_develop_missing_text(slug), check="P4")
    tracking = f"refs/remotes/origin/{DEVELOP_BRANCH}"
    fetch_endpoint = f"git fetch origin {DEVELOP_TRACKING_REFSPEC}"
    fetch_timeout = _git_timeout(fetch_endpoint)
    try:
        run_git(repo_dir, ["fetch", "origin", DEVELOP_TRACKING_REFSPEC], fetch_timeout)
    except Exception as exc:
        raise _unavailable(fetch_endpoint, exc) from exc
    try:
        present = has_ref(repo_dir, tracking)
    except Exception as exc:
        raise PreflightError(
            f"preflight P4a failed: could not read {tracking} in {repo_dir}: "
            f"{_cap(str(exc))}. Fail-closed.",
            check="P4",
        ) from exc
    if not present:
        # The remote has develop and the explicit fetch succeeded, yet the ref is absent: an
        # unexplained clone state, not a missing branch. Defer; never ask for develop to be made.
        raise _unavailable(
            f"git show-ref {tracking}",
            RuntimeError(f"{tracking} absent after an explicit fetch of an existing develop"),
        )

    # P4b / P4c, per repo the remotes name.
    undetermined: list[_Undetermined] = []
    problems: list[str] = []
    for owner, repo in repos:
        meta = fetcher.fetch(f"repos/{owner}/{repo}")
        if meta.kind == "undetermined":
            undetermined.append(_Undetermined(owner, repo, meta.endpoint, meta.reason))
            continue
        if meta.kind == "terminal":
            problems.append(
                f"preflight P4b failed: could not fetch repos/{owner}/{repo}: "
                f"{meta.detail}. Fail-closed."
            )
            continue
        default_branch = meta.value.get("default_branch") if isinstance(meta.value, dict) else None
        if default_branch != REQUIRED_DEFAULT_BRANCH:
            problems.append(
                f"preflight P4b failed: {owner}/{repo}'s default branch is {default_branch!r}, "
                f"not 'main' (docs/branch-flow.md). Set it back to main."
            )
        rules = fetcher.fetch(f"repos/{owner}/{repo}/rules/branches/{DEVELOP_BRANCH}")
        if rules.kind == "undetermined":
            undetermined.append(_Undetermined(owner, repo, rules.endpoint, rules.reason))
            continue
        if rules.kind == "terminal":
            problems.append(
                f"preflight P4c failed: could not fetch rules for "
                f"{owner}/{repo}@develop: {rules.detail}. Fail-closed."
            )
            continue
        if not isinstance(rules.value, list) or rules.value:
            ids = sorted(
                {str(r.get("ruleset_id")) for r in rules.value if isinstance(r, dict)}
                if isinstance(rules.value, list)
                else {"?"}
            )
            problems.append(
                f"preflight P4c failed: a ruleset applies to {owner}/{repo}@develop "
                f"(ruleset ids {ids}); it stops the loop merging into develop. Remove develop "
                f"from it (docs/onboarding-a-project.md)."
            )
    if problems:
        raise PreflightError("\n".join(problems), check="P4")
    if undetermined:
        first = undetermined[0]
        raise PreflightDeferredError(
            owner=first.owner,
            repo=first.repo,
            endpoint=first.endpoint,
            attempts=fetcher.attempts_total,
            last_stderr=fetcher.last_detail,
            reason=DEVELOP_CHECK_UNAVAILABLE,
            checked=fetcher.checked,
            unchecked=fetcher.unchecked,
        )


# --------------------------------------------------------------------------- #
# Default I/O — subprocess-based; injectable for tests
# --------------------------------------------------------------------------- #


def _default_remote_reader(repo_dir: Path) -> list[tuple[str, str]]:
    """Return ``[(remote_name, url), ...]`` from ``git -C repo_dir remote -v``.

    Both fetch and push entries are surfaced — a push URL differing from a fetch
    URL still has to pass P2. Sort order is git's own (insertion order), not
    guaranteed to be stable, but P2 iterates all entries so order does not
    change the verdict.
    """
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "-v"],
        capture_output=True,
        text=True,
        check=True,
    )
    entries: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        # Each line: `<name>\t<url> (fetch|push)` — split() collapses the tab.
        if len(parts) >= 2:
            entries.append((parts[0], parts[1]))
    return entries


def _default_hooks_path_reader(repo_dir: Path) -> str | None:
    """Return the effective ``core.hooksPath`` for ``repo_dir``, or ``None`` if unset.

    Effective, not ``--local``: git honours a global/system value too, and the
    question P3 asks is "will a commit here run the guard". ``--path`` applies
    git's own ``~`` expansion. ``git config --get`` exits 1 with empty output
    for an unset key; that is the only non-zero exit read as "unset". Any
    other failure raises, so P3 fails closed.
    """
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--get", "--path", "core.hooksPath"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 1 and not proc.stdout.strip():
        return None
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
        )
    return proc.stdout.strip()


def _default_git_runner(repo_dir: Path, args: list[str], timeout_s: float) -> None:
    """``git -C repo_dir <args>``; raises on a non-zero exit (stderr carried) or a timeout."""
    subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=timeout_s,
    )


def _default_remote_branch_probe(repo_dir: Path, branch: str, timeout_s: float) -> bool:
    """``git ls-remote --exit-code --heads origin refs/heads/<branch>``: exit 0 present, exit 2
    (no matching ref) absent, anything else — including a timeout — raises."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "ls-remote",
            "--exit-code",
            "--heads",
            "origin",
            f"refs/heads/{branch}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 2:
        return False
    raise subprocess.CalledProcessError(
        proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
    )


def _default_ref_reader(repo_dir: Path, ref: str) -> bool:
    """``git show-ref --verify --quiet <ref>``: exit 0 present, 1 absent, anything else raises."""
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "show-ref", "--verify", "--quiet", ref],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise subprocess.CalledProcessError(
        proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
    )


def _default_api_caller(endpoint: str, timeout_s: float) -> Any:
    """Call ``gh api <endpoint>`` and return the parsed JSON body.

    ``gh`` stays the client (design v1 D-1): P1 asks whether the identity that pushes can
    bypass, and that identity is gh's own credential. A non-zero exit becomes
    :class:`subprocess.CalledProcessError` carrying gh's stderr, which :func:`classify_gh_failure`
    reads; ``timeout`` makes :func:`subprocess.run` kill the child and raise
    :class:`subprocess.TimeoutExpired` (transient). Either way the role is not started.
    """
    proc = subprocess.run(
        ["gh", "api", endpoint],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=timeout_s,
    )
    return json.loads(proc.stdout)


def _default_git_toplevel(path: Path) -> Path | None:
    """Return the resolved git toplevel for ``path``, or ``None``.

    ``None`` covers every case where a toplevel cannot be established: the
    path is not inside any git working tree, ``git`` is not on PATH, the path
    does not exist, or the subprocess fails for any other reason. Callers
    treat ``None`` as "no shared-``.git`` concern applies" — a path with no
    git tree cannot walk upward into another repo's ``.git``. See the
    ``GitToplevel`` type alias for the msg-1296 rationale.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    top = proc.stdout.strip()
    if not top:
        return None
    try:
        return Path(top).resolve()
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# Tier-C rules file drift — warning only (T-tier-c-six-articles-security-boundary msg-9912 A)
# --------------------------------------------------------------------------- #


def tierc_rules_drift(runtime: Path, template: Path | None = None) -> str | None:
    """Compare the runtime Tier-C rules file with the packaged template; a warning or ``None``.

    Design: Bohr msg-9912 A / msg-9914 Obj-1 / msg-9916 Obj-2-1 (Einstein msg-9913 / 9917: a
    warning, never a refusal). Jev reads ``<data_dir>/config/tierc_rules.toml``, never the
    template, and ``init-config`` never overwrites it, so a template update does not reach
    production by itself. This names the gap at startup without stopping anything: the runtime
    file may differ on purpose (``docs/deploy.md`` "Tier-C rules file (six articles)" records
    why, and that record — not the absence of this warning — is what completes a deploy).

    The comparison is on rule ids, ``text`` and ``note`` (as parsed), not on bytes, so comments
    and formatting never warn. The message names both sha256 values and the ids missing from the
    runtime file (``missing rule_6``), present only in it, or worded differently.

    A runtime file that is missing or malformed raises the same
    :class:`~spirrow_mindwire.decider.questions.TierCRulesError` the Decider's own load raises at
    startup, so it is reported exactly as it is today; the caller decides what to do with it.
    """
    from .decider.questions import load_tierc_rules, tierc_rules_template_path

    live = load_tierc_rules(runtime)
    tpl = load_tierc_rules(template if template is not None else tierc_rules_template_path())
    live_by_id = {r.id: (r.text, r.note) for r in live.rules}
    tpl_by_id = {r.id: (r.text, r.note) for r in tpl.rules}
    missing = [rid for rid in tpl_by_id if rid not in live_by_id]
    extra = [rid for rid in live_by_id if rid not in tpl_by_id]
    differ = [rid for rid in tpl_by_id if rid in live_by_id and live_by_id[rid] != tpl_by_id[rid]]
    if not (missing or extra or differ):
        return None
    parts = [
        f"tierc rules file {live.source} differs from the packaged template "
        f"(runtime rules_sha256={live.sha256}, template rules_sha256={tpl.sha256})"
    ]
    if missing:
        parts.append("missing " + ", ".join(missing))
    if differ:
        parts.append("worded differently " + ", ".join(differ))
    if extra:
        parts.append("not in the template " + ", ".join(extra))
    parts.append('see docs/deploy.md "Tier-C rules file (six articles)"')
    return "; ".join(parts)


__all__ = [
    "DEVELOP_BRANCH_MISSING",
    "DEVELOP_CHECK_UNAVAILABLE",
    "PREFLIGHT_CALL_TIMEOUT_S",
    "PREFLIGHT_DEADLINE_S",
    "PREFLIGHT_DEFERRED_EXIT_CODE",
    "PREFLIGHT_DEFERRED_PAYLOAD_PREFIX",
    "PREFLIGHT_MAX_ATTEMPTS",
    "PREFLIGHT_OK_PREFIX",
    "PREFLIGHT_REFUSED_EXIT_CODE",
    "PREFLIGHT_REFUSED_PAYLOAD_PREFIX",
    "PREFLIGHT_RETRY_DELAYS_S",
    "ApiCaller",
    "Clock",
    "GitToplevel",
    "HooksPathReader",
    "PreflightCheck",
    "PreflightDeferredError",
    "PreflightError",
    "RemoteReader",
    "Sleep",
    "classify_gh_failure",
    "classify_gh_output",
    "emit_preflight_deferred_payload",
    "emit_preflight_ok",
    "emit_preflight_refused_payload",
    "preflight_develop_flow",
    "preflight_gate",
    "tierc_rules_drift",
]
