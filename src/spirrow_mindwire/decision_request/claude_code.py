"""Claude Code backend for the decision-request composer (slice S3).

SOT for this file: ``spec/slices/S3-claude-code-composer.md``. Every
decision annotated ``D-3x`` below points at that document; when they
disagree, the spec wins and this file gets updated to match (see the
"Conflict rule: file wins" clause in the spec header, restated per
msg-1406 / §20.2).

Design intent (verbatim from the spec, D-35..D-43):

- **D-35** headless subprocess, one process per stop, no daemon.
- **D-36** child gets NO tools (structural, not prompt-level, enforcement
  of I-1 / I-5). `--allowedTools ""` and `--disallowedTools "*"`.
- **D-37** child does not inherit role context: `settings-source` off,
  cwd OUTSIDE the repo, env scrubbed. ``argv_digest`` in extras so an
  operator can retro-check the launch shape.
- **D-38** tail fetched Python-side (in the CLI), NEVER by the child
  (which stays chatroom-mute per D-36). The composer here only renders
  what the CLI already put in ``request.tail`` — it does not fetch.
- **D-39** prompt = one system + one user, no few-shot. ``PROMPT_VERSION``
  is recorded to extras so a retrospective can bind quality to a version.
- **D-41** every failure mode fail-opens through the exception hierarchy;
  I-2 is preserved (the wrapper falls back to the raw ping).
- **D-42** cost / latency / model / turns propagated verbatim from the
  child's structured output. Model name is NEVER hard-coded here.
  (2026-09-14) The model the child is ASKED to run is now a knob —
  :data:`DEFAULT_MODEL`, per the cost-reduction design §7 — which does not
  weaken D-42: what lands in the envelope is still whatever the child
  reports having run, never this request.
- **D-43** child stdout is decoded EXPLICITLY as UTF-8 (bytes → utf-8);
  ``subprocess.run(..., text=True)`` is DELIBERATELY not used because
  the platform default (cp932 on the Windows deploy host) would mojibake
  Japanese under the same failure shape §14 caught on the outer
  boundary.

Value-object policy (spec §19.4 冒頭): ports and value objects are NOT
modified in S3. Extras are attached via a duck-typed
:attr:`ClaudeCodeComposer.last_extras` attribute that :func:`compose_once`
reads with ``getattr`` — see ``spec/slices/S3-claude-code-composer.md``
"Extras carrier" for the rationale.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .exceptions import (
    DecisionComposerEmptyError,
    DecisionComposerError,
    DecisionComposerReferredBackError,
    DecisionComposerTimeoutError,
)
from .v4_answer import HumanCard, ReferBack, validate_v4_card
from .value_objects import (
    DecisionOption,
    DecisionRequestInput,
    DecisionRequestOutput,
)

# --------------------------------------------------------------------------- #
# Constants (spec §D-35, §D-39, §D-42)
# --------------------------------------------------------------------------- #

DEFAULT_CLAUDE_CLI = "claude"
"""Executable name for the Claude Code CLI. Overridable via constructor.

Kept as a plain name (not a path) so that PATH resolution in the child's
scrubbed environment is what wins — the deploy host and CI both put a
resolvable ``claude`` on PATH, and a hard-coded path here would silently
diverge from what an operator sees when they run the same command by hand.
"""

DEFAULT_TIMEOUT_SECONDS = 240

DEFAULT_MODEL: str | None = "haiku"
"""Model the child runs on — the cost-reduction design's §7 row for this generator.

The composer writes a short, formulaic envelope (a question, two or three options, a
recommendation) from a bounded tail. Nothing in that needs a frontier model, and it fires on
every parked thread on every sweep tick, so it is the clearest case in §7's table of "定型生成。
frontier を通す理由がない".

``"haiku"`` is the CLI's own alias rather than a pinned id, deliberately: pinning
``claude-haiku-4-5-20251001`` here would make this file a place that goes stale when the alias
moves, and D-42 already says the model NAME is never hard-coded here — what is recorded in the
envelope is whatever the child reports having actually run, not this request.

Set to ``None`` to send no ``--model`` flag at all, which restores the pre-2026-09-14 behaviour
(the child runs on the CLI's default, currently a frontier model). That is the escape hatch if a
Haiku-composed envelope ever reads worse than the raw ping it replaces — measure before
reverting: I-2 already guarantees a failed composer falls back to the raw ping, so the downside
of a weaker model is a weaker question, not a missed notification."""
"""Wall-clock ceiling for one child invocation.

Matches the S2 wrapper's ``$DecisionComposerTimeoutSeconds`` (also 60 s).
The number is not duplicated in the wrapper's config — the wrapper passes
its own value in explicitly. This is the fallback for callers who did not
plumb one through (tests, ad-hoc).

**D-57 (Tier-C, 2026-09-15)**: 240 s. The ceiling is now derived by a
rule rather than argued case by case — *the longest elapsed on record for
a run that SUCCEEDED, plus buffer*, revised upward whenever a longer
successful run is measured. Takahito's call, and the reasoning is the
service's shape: this is not a product with users waiting on it. A
ceiling that is too high costs a slower fallback to the raw ping on the
rare failure; a ceiling that is too low costs the composed question
itself on a perfectly good run. Those are not symmetric here.

Measurements on record (all real backend, ``composer_status=ok``):

===========  ==========  ====================================
elapsed      prompt      input
===========  ==========  ====================================
33,812 ms    v1          A-18, voxelworld T-T227, 21,026 chars
40,213 ms    v1          A-20 baseline (Tier-C §2, 2026-08-22)
109,530 ms   v2          A-19 rev2, mindwire T-quarantine, 25,105 chars
153,183 ms   v3          A-19 rev2, same input
===========  ==========  ====================================

240 s is 153,183 ms + ~57 %. **The two largest numbers were measured on
the services host, not the deploy host**, because the A-19 rev2 A/B was
run there; the 2.7x gap against the 40 s baseline is therefore confounded
with the host. Under D-57 that does not block the raise (240 s is above
every recorded success either way), but it does mean the next
measurement on the loop host is the one that should drive the following
revision.

**What replaced D-45 clause 4.** D-45 said not to raise this unilaterally
and to report to Tier-C instead, because going above 60 s "changes the
trade-off's shape". That report happened: with the v2 prompt the default
60 s produced ``composer_status=timeout`` on a live thread. Tier-C's
answer was the rule above, so a future implementer measuring a longer
successful run should apply it — three sites, one commit — and record the
measurement in the table. **The rule is still bounded by "SUCCEEDED":** a
run that timed out is not evidence about how long the work takes, so it
never sets the ceiling.

**Still not traded away (D-45 clause 2, unchanged)**: the tail is not
trimmed to buy latency. A-18 records the 21 KB input producing a
high-quality question; trading quality for latency defeats the purpose of
case B. The ceiling only bounds how long the wrapper waits before falling
back — I-2 still fires the raw ping — and the measured human response
latency is 8-11 h (msg-1370 §1), against which even 240 s is noise.
"""

PROMPT_VERSION = "5"
"""The NEWEST prompt version; bumped whenever a system-prompt text below changes.

It is not necessarily the version a composer runs: that is the composer's
``prompt_version`` (default :data:`DEFAULT_PROMPT_VERSION`, kept at ``"3"`` until v5 is
switched on), and THAT is what is written to ``envelope.extras["prompt_version"]`` so a
future retrospective can bind output quality to a prompt revision without
archaeology. Version bumps are additive edits to this string — the
number does not need to be semver, just monotonic.

**v2 (D-46 rev2 / D-47 / D-48 rev2 / D-49 / D-50 rev2 / D-51 / D-52 /
D-53 rev2)**: the v1 prompt produced questions a Discord-only reader
could not follow — thread-internal labels (``D-0``) and code identifiers
(``FFieldRegularizeParams``) were used without gloss (msg-1461 §2's
before-example). v2 (a) requires plain-word restatement of internal
labels and code identifiers on first use, forced into an (a)/(b)
branch so the model cannot satisfy an affirmative "explain it"
imperative by inventing an explanation (D-46 rev2); (b) drops the
numeric length target that reintroduced brevity pressure (D-48 rev2);
(c) puts each explanation in its own sentence to avoid garden-path
nesting (D-52); (d) carries a full PR/issue/ticket/dashboard URL when
the tail supplies one, and refuses to fabricate one from a bare number
(D-53 rev2 — msg-1464 §30.2). D-49 pins the exact prompt text as a
sha256 digest tied to this version string; see
:mod:`tests.test_claude_code_composer` ``TestPromptDigestPin``.

**v3 (D-55 / D-46 rev3 / D-56)**: measured on the live dashboard
2026-09-14 — every option v2 produced named an *agent* ("Let Bohr
proceed as written", "Stop the agent loop and read the specification
yourself", "Direct Bohr to settle the disagreement with Einstein"), so
the reader was choosing **whose proposal to adopt** rather than **how to
solve the problem**. Takahito: "僕が判断すべきは誰の意見を採用するかじゃ
なくて、問題をどう解決するか。結果的に誰かの意見を採用することになるけど、
それは結果であって判断軸じゃない". v3 (a) redefines ``options[].label``
as a way to resolve the problem, with the agent-as-subject form named
and forbidden, and gain/loss required to share one comparable axis
(D-55); (b) replaces the "has NOT read this thread" reader with the
project's **owner** — the v2 reader model made the composer gloss the
project itself ("a system called spirrow-mindwire") while the actual
reader owns it; the thread-interior gloss of rules 3/4 is unchanged and
is the part that was always load-bearing (D-46 rev3); (c) narrows
``unknowns`` from "everything you did NOT verify" to what could change
which option is right, and forbids unknowns about the reader's own
identity or intent — v2 emitted 12 unknowns on one request, including
"Whether Takahito, named as the person who decides quarantine release,
is the reader of this decision request" (D-56).

**No length target is introduced in v3.** D-48 rev2 removed the numeric
target because brevity pressure produced text the reader could not
follow, and that finding stands. The length reduction v3 aims at comes
from dropping content the owner does not need (the project explainer,
the thread's history, unknowns that cannot move the decision), not from
compressing what remains. A separate on-demand summary renders these
requests short on the dashboard when the reader wants that view, which
is what removes the last reason to push brevity into this prompt.

**v4 (question etiquette §5/§6; thread
T-decision-composer-prompt-v4-question-etiquette, design rev.2 §1 msg-12836
through rev.11 msg-12892)**: the model answers in one of two shapes. Shape H
is the v3 card with ``"route": "human"`` and a REQUIRED recommendation;
shape R (``"route": "refer_back"``, kind ``means_only`` / ``needs_supplement``)
sends a question that is only a choice of means, or one no tail fact lets the
model recommend on, back to the agents instead of onto the board. Rule 11
classifies means vs goal; rule 12 asks for gain/loss in the reader's words
(experience, cost, schedule). The checkable part of these norms is enforced by
:mod:`.v4_answer`, not by this wording alone.

v4 is shipped OFF: :data:`DEFAULT_PROMPT_VERSION` stays ``"3"`` until the
recovery path and Magickit's board contract are deployed (design rev.5 §2).

**v5 (question etiquette v1.2 §0/§6; msg-13950, msg-13952, msg-13955, msg-13958)**:
v4 with rules 5 and 11 reworded so a question that falls under 六ヶ条 is never sent
back. The user prompt carries ``tier_c: true|false`` (read before the call with the
conductor's ``declares_tier_c``); on ``tier_c: true`` shape R is forbidden, a means
question is rewritten only when the rewrite keeps the original decision and its cost
or scope, and a card with no recommendation carries ``recommendation_absent`` (kind
``tier_c_unwritable``). There is no ``not_needed`` card: a request only for work a person
must do or for information has no two options to decide between, so it is not a decision
card (PR #762 gate round 1, Obj-1-5, fix_cut). Rule 5 also admits an
estimate with its basis where measuring would not be proportionate (§3). v4 is
retired: its digest row stays as history (D-54) and it can no longer run; no stored
record with ``prompt_version`` "4" was found on any host the implementer could check
(msg-13954). v5 is shipped OFF like v4 was: turning it on is F (``--prompt-version 5``).
"""

PROMPT_DIGESTS: Mapping[str, str] = {
    "2": "4b7a8119a514a14ec9728440958149accf9ff5173457cc9aa438932af59859c4",
    "3": "00b9fa523f56729135a1208ad9ecafa06adfb4d58405b0e9c40c0a2a87f74c4b",
    "4": "21b8e9f218f3e16fb7b4f9d3484c9671235fb8d842005cbdf2fc101a1156f6bb",
    "5": "a6fc32b8b7d5914771c7cd149ee059d749f8f0a2042286f5e07bb90355fc23a8",
}
"""Version string -> ``sha256(_SYSTEM_PROMPT.encode('utf-8')).hexdigest()``
of the prompt text that shipped under that version.

**D-49**: `prompt_version` is a runtime observability invariant — the
extras key is only useful for retrospective if the version string and
the prompt text stay bound. A silent edit that changes the text without
bumping the version would poison every retrospective downstream. This
mapping plus its regression test in
:mod:`tests.test_claude_code_composer` (``TestPromptDigestPin``) is the
minimum enforcement of the bond. Recomputing:
``python -c "import hashlib; from spirrow_mindwire.decision_request.claude_code
import _SYSTEM_PROMPT; print(hashlib.sha256(_SYSTEM_PROMPT.encode('utf-8')).hexdigest())"``.

**D-54 — maintenance rule.** A version bump ADDS a row here and moves
:data:`PROMPT_VERSION` to match, in the SAME commit as the prompt-text
edit. **Existing rows are never edited.** Rewriting a row in place is
how a text edit gets laundered without a version bump; adding a row is
always safe, changing one is always suspect, and that distinction is
what a reviewer should look for in a diff of this mapping. The single
``TestPromptDigestPin`` case reads ``PROMPT_DIGESTS[PROMPT_VERSION]``,
so it stays correct at every version and is never duplicated per
version. Note this convention is diff-visible but NOT test-enforced —
detecting a rewritten row needs git history, which no test here reads.
"""

DEFAULT_PROMPT_VERSION = "3"
"""The prompt version a composer runs when the caller names none: the v4 feature flag.

Design rev.5 §2 (msg-12869): the whole v4 path stays off until Magickit's board can show
recovery items. Turning the new path on is the caller passing ``prompt_version="5"`` (the
CLI's ``--prompt-version 5``); this default is not edited to do it. ``"4"`` is retired and
refused (msg-13955).
"""

_INTERNAL_TAIL_BODY_HARD_CEILING = 10_000
"""Absolute per-body ceiling applied here regardless of what the caller set.

Belt-and-braces for D-38: the CLI applies the caller's ``--body-cap`` (default
4000) before handing the tail over, but a caller that forgot to cap would
still be bounded by this. Set well above the CLI default so a legitimate
larger cap (a future 8000-char experiment) is not clipped silently.
"""


# --------------------------------------------------------------------------- #
# Subprocess-runner seam (D-37 test surface)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SubprocessResult:
    """What the runner returns; a subset of :class:`subprocess.CompletedProcess`.

    Bytes, not text: D-43 requires an explicit UTF-8 decode step in the
    composer, and returning ``str`` here would obscure whether the runner
    already decoded (and thus whether the cp932 boundary bug reappeared).
    """

    returncode: int
    stdout: bytes
    stderr: bytes


class SubprocessRunner(Protocol):
    """Callable that runs one child process and returns bytes.

    Broken out so tests can inject a fake runner without spawning
    ``claude``. The real implementation is :func:`_default_runner` below.
    """

    def __call__(
        self,
        *,
        argv: list[str],
        input_bytes: bytes,
        cwd: str,
        timeout: float,
        env: dict[str, str],
    ) -> SubprocessResult:  # pragma: no cover
        ...


def _default_runner(
    *,
    argv: list[str],
    input_bytes: bytes,
    cwd: str,
    timeout: float,
    env: dict[str, str],
) -> SubprocessResult:
    """Real subprocess runner.

    D-43 lives here: ``capture_output=True`` returns bytes; we do NOT set
    ``text=True`` / ``encoding=...`` — decode is the composer's job so
    it can be done explicitly as UTF-8.
    """
    completed = subprocess.run(
        # allowlist inside _build_argv; no shell=True, no user string.
        argv,
        input=input_bytes,
        capture_output=True,
        cwd=cwd,
        timeout=timeout,
        env=env,
        check=False,  # non-zero exit is handled by D-41 mapping, not a raise.
    )
    return SubprocessResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


# --------------------------------------------------------------------------- #
# Composer
# --------------------------------------------------------------------------- #


DEFAULT_COMPOSER_IDENTITY = "Composer"
"""Default identity_name for :class:`ClaudeCodeComposer`.

I-5 forbids this from shadowing a design-roster role (Bohr / Heisenberg /
Einstein). "Composer" is deliberately picked to be unmistakable: it names
the role of this piece and cannot be misread as one of the three
designers. The wrapper's operator config is the enforcement surface — a
deploy that overrides ``MINDWIRE_DECISION_COMPOSER_IDENTITY=Bohr`` is
the operator's mistake to see.
"""


class ClaudeCodeComposer:
    """Compose a decision request by shelling out to ``claude``.

    Instances are single-use in the sense that ``last_extras`` is
    overwritten on every ``compose()`` call — do NOT share one instance
    between concurrent stops. The CLI (:mod:`.cli`) constructs one per
    invocation, which is the only production caller.

    The class deliberately does NOT hold any long-lived resources
    (no ``claude`` daemon, no cached process) — D-35: one process per
    stop. Every ``compose()`` call is a fresh subprocess.
    """

    identity_name: str
    """See :class:`DecisionRequestComposer.identity_name`."""

    last_extras: dict[str, str]
    """Per-call telemetry for the envelope's ``extras`` field.

    Populated by :meth:`compose`; read by :func:`.cli.compose_once`
    via ``getattr(composer, "last_extras", {})``. This attribute is the
    "extras carrier" the S3 spec references — it lets us record backend
    telemetry without adding a field to :class:`DecisionRequestOutput`
    (spec §19.4 冒頭: "port も value object も PS 側も形を変えない").
    """

    def __init__(
        self,
        *,
        identity_name: str = DEFAULT_COMPOSER_IDENTITY,
        cli_path: str = DEFAULT_CLAUDE_CLI,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        cwd: str | None = None,
        runner: SubprocessRunner | None = None,
        model: str | None = DEFAULT_MODEL,
        prompt_version: str = DEFAULT_PROMPT_VERSION,
    ) -> None:
        if prompt_version not in _PROMPTS_BY_VERSION:
            raise ValueError(
                f"unknown prompt_version {prompt_version!r}; known: {sorted(_PROMPTS_BY_VERSION)}"
            )
        self.identity_name = identity_name
        self._prompt_version = prompt_version
        self._cli_path = cli_path
        self._timeout_seconds = timeout_seconds
        # §7 of the cost-reduction design. ``None`` sends no --model flag (CLI default).
        self._model = model
        # D-37: cwd OUTSIDE the repo. tempfile.gettempdir() gives an
        # OS-specific temp dir we never write to — the child launches
        # there, walks upward looking for CLAUDE.md, and finds nothing
        # (or finds unrelated files that are ignored). Callers can
        # override for tests.
        self._cwd = cwd if cwd is not None else tempfile.gettempdir()
        self._runner = runner if runner is not None else _default_runner
        self.last_extras = {}
        self.head_tier_c: bool | None = None
        """Whether the head is Tier-C, as the CLI read it with the conductor's own
        ``declares_tier_c`` before the call (msg-13958 option (i); an unreadable head is
        Tier-C). ``None`` means nobody classified the head, and the v5 path then treats
        it as Tier-C (PR #762 gate round 1, Obj-1-4; pinned by
        ``tests/test_v4_composer.py::TestHeadTierC::test_unclassified_v5_head_is_tier_c``).
        It holds for one :meth:`compose` call only: compose reads it and resets it to
        ``None`` (gate round 2, Obj-2-5), so it is set again before every request.
        Used on the v5 path only (prompt version ``"5"``): it goes into the user prompt and into
        :func:`.v4_answer.validate_v4_card`; v3 ignores it. Pinned by
        ``tests/test_v4_composer.py::TestHeadTierC``."""

    # ---- public API ------------------------------------------------------- #

    def compose(self, request: DecisionRequestInput) -> DecisionRequestOutput:
        """Run one child process and return the composed output.

        Failure surface (D-41):

        - :class:`DecisionComposerTimeoutError` on
          :class:`subprocess.TimeoutExpired`.
        - :class:`DecisionComposerError` on missing binary, non-zero
          exit, un-parseable CLI JSON, missing model text, un-parseable
          model JSON.
        - :class:`DecisionComposerEmptyError` on empty ``question`` or
          fewer than 2 ``options``.

        Any other exception the runner or the parser raises is
        propagated — the CLI's outer ``except Exception`` (:func:`.cli.compose_once`)
        catches those and packages an ``error`` envelope, so I-2 is
        never bypassed. This method deliberately does not swallow
        unexpected errors; a broken backend that raised the wrong class
        is worth surfacing verbatim in the envelope.
        """
        # Reset extras first, so a re-run on the same instance never
        # accidentally shows the previous call's telemetry.
        self.last_extras = {}
        # Consume the head's classification for this one call (PR #762 gate round 2,
        # Obj-2-5): it is read once, used for both the user prompt and validation, and
        # cleared before anything can fail, so a reused composer never carries an
        # earlier head's clearance to an unclassified one. Pinned by
        # tests/test_v4_composer.py::TestHeadTierC::test_reused_composer_does_not_carry_clearance.
        tier_c = self.head_tier_c is not False
        self.head_tier_c = None

        system_prompt = self._render_system_prompt()
        user_prompt = self._render_user_prompt(request, tier_c=tier_c)
        argv = self._build_argv(system_prompt=system_prompt)
        argv_digest = self._digest_argv(argv)
        env = self._make_child_env()

        # Record baseline extras BEFORE spawning the child, so every failure
        # branch below — including subprocess.TimeoutExpired and
        # FileNotFoundError (which SKIP the whole post-runner block) — still
        # surfaces the argv digest and neutral-cwd fingerprint in the envelope.
        # This is what makes A-3 diagnostics ("did that timed-out call actually
        # launch under the neutral setup?") answerable from the envelope alone
        # without re-running the composer. Placing the assignment AFTER the
        # runner call was a bug caught by the pr-gate on PR #169 — the timeout
        # and spawn-failure paths would have lost the fingerprint precisely
        # when it is most needed.
        self.last_extras = {
            "backend": "claude-code",
            "argv_digest": argv_digest,
            "prompt_version": self._prompt_version,
            "cwd": self._cwd,
        }

        try:
            result = self._runner(
                argv=argv,
                input_bytes=user_prompt.encode("utf-8"),
                cwd=self._cwd,
                timeout=self._timeout_seconds,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise DecisionComposerTimeoutError(
                f"claude CLI timed out after {self._timeout_seconds}s"
            ) from exc
        except FileNotFoundError as exc:
            raise DecisionComposerError(f"claude CLI not found ({self._cli_path}): {exc}") from exc
        except OSError as exc:
            raise DecisionComposerError(
                f"claude CLI failed to start ({self._cli_path}): {exc}"
            ) from exc

        # D-43: explicit UTF-8 decode. `errors="replace"` chosen over `strict`
        # so a stray malformed byte in stderr does not sink the whole path —
        # the child's ok output is what actually matters, and a replacement
        # character in a diagnostic message is still readable.
        stdout_text = result.stdout.decode("utf-8", errors="replace")
        stderr_text = result.stderr.decode("utf-8", errors="replace")

        if result.returncode != 0:
            stderr_tail = stderr_text.strip().splitlines()[-5:]
            raise DecisionComposerError(
                f"claude CLI exit={result.returncode}; stderr tail: {stderr_tail}"
            )

        # The Claude Code CLI's `--output-format json` shape: one top-level
        # object with `result` (the assistant text), plus `duration_ms`,
        # `total_cost_usd`, `num_turns`, `model`. Keys can vary across CLI
        # versions — we pull known aliases and skip missing keys silently.
        try:
            cli_json = json.loads(stdout_text)
        except json.JSONDecodeError as exc:
            raise DecisionComposerError(
                f"claude CLI stdout is not JSON: {exc}; head: {stdout_text[:200]!r}"
            ) from exc
        if not isinstance(cli_json, dict):
            raise DecisionComposerError(
                f"claude CLI stdout JSON is not an object: type={type(cli_json).__name__}"
            )

        # D-42: fold known telemetry into extras. Whatever the child reports.
        # Model name is NEVER hard-coded here — msg-1370 §2 port neutrality.
        _fold_telemetry(cli_json, self.last_extras)

        result_text = _extract_result_text(cli_json)
        if result_text is None:
            raise DecisionComposerError(
                "claude CLI JSON has no assistant text (looked for keys: result, text, output)"
            )

        try:
            answer = _parse_json_from_result_text(result_text)
        except ValueError as exc:
            raise DecisionComposerError(
                f"claude output is not valid JSON: {exc}; head: {result_text[:200]!r}"
            ) from exc

        if self._prompt_version == "3":
            return _shape_composer_answer(answer, tail_used=len(request.tail))
        if self._prompt_version != "5":
            # Unreachable while the constructor refuses every version outside
            # _PROMPTS_BY_VERSION; kept so a version added there without an answer path
            # fails here instead of silently taking the v5 path (msg-13956 Obj-5-1).
            raise DecisionComposerError(
                f"no answer path for prompt_version {self._prompt_version!r}"
            )
        verdict = validate_v4_card(
            answer,
            tail_msg_ids={m.msg_id for m in request.tail},
            tail_used=len(request.tail),
            tier_c=tier_c,
        )
        if isinstance(verdict, ReferBack):
            self.last_extras["composer_route"] = "refer_back"
            raise DecisionComposerReferredBackError(verdict)
        assert isinstance(verdict, HumanCard)
        self.last_extras["composer_route"] = "human"
        absent = verdict.recommendation_absent
        if absent is not None:
            # The audit record of a card with no recommendation (msg-13952): since gate
            # round 1 (Obj-1-5) the only kind that reaches here is tier_c_unwritable,
            # which is counted as a shortfall.
            self.last_extras["recommendation_absent_kind"] = absent.kind
            self.last_extras["recommendation_absent_reason"] = absent.reason
            self.last_extras["recommendation_shortfall"] = "true" if absent.shortfall else "false"
        return verdict.output

    # ---- prompt helpers --------------------------------------------------- #

    def _render_system_prompt(self) -> str:
        """The system prompt. D-39 (a)..(e).

        The text is intentionally boring: this is not where a composer
        gets clever. Every property (does-not-decide, ≥2 options, each
        label naming a way to resolve the problem rather than an agent
        to dispatch (D-55), gain/loss on one comparable axis, one
        recommendation with a fact-grounded reason, decision-bearing
        unknowns declared, JSON only) is stated as a hard rule so the
        rejection at the parse stage is unambiguous when a rule breaks.
        """
        return _PROMPTS_BY_VERSION[self._prompt_version]

    def _render_user_prompt(self, request: DecisionRequestInput, *, tier_c: bool = True) -> str:
        """The user prompt. D-38 shape (see spec §D-39 "User-prompt shape").

        Everything the model sees comes from ``request``. There is no
        hidden context; F-1's "what wasn't enough?" report can be
        reconstructed from the tail exactly as it was handed in.
        """
        header_lines = [
            f"project: {request.project}",
            f"thread: {request.thread_title or request.thread_id} ({request.thread_id})",
            (
                f"last message: {request.last_msg_id}, "
                f"stop_reason={request.stop_reason}, rounds={request.rounds}"
            ),
        ]
        if self._prompt_version == "5":
            # v5 path only: v3's user prompt stays byte-for-byte as it was (msg-13959).
            # ``tier_c`` is the classification compose() consumed for this call.
            header_lines.append(f"tier_c: {'true' if tier_c else 'false'}")
        header = "\n".join(header_lines)

        if request.tail:
            body_parts: list[str] = []
            for m in request.tail:
                body = m.body
                if len(body) > _INTERNAL_TAIL_BODY_HARD_CEILING:
                    body = body[:_INTERNAL_TAIL_BODY_HARD_CEILING] + "… (省略)"
                body_parts.append(f"--- {m.msg_id} by {m.author} ---\n{body}")
            tail_block = (
                f"tail (last {len(request.tail)} of {request.total_messages} messages):\n\n"
                + "\n\n".join(body_parts)
            )
        else:
            tail_block = (
                f"tail (0 of {request.total_messages} messages): "
                "no tail was provided; ground the recommendation in what is stated "
                "in the header and record unknowns for anything the tail would "
                "normally answer."
            )

        return (
            f"{header}\n\n{tail_block}\n\n"
            "Task: read the tail and produce the decision-request JSON described in the "
            "system prompt. Output JSON only."
        )

    # ---- process helpers -------------------------------------------------- #

    def _build_argv(self, *, system_prompt: str) -> list[str]:
        """Construct the child's argv.

        D-36: no tools. D-37: settings source off. The concrete flag names
        (``--allowedTools`` / ``--disallowedTools`` / ``--setting-sources``)
        are what the current Claude Code CLI uses; if a future version
        renames them, this list is the single place to update.
        """
        argv = [
            self._cli_path,
            "-p",  # print / headless
            "--output-format",
            "json",
            "--allowedTools",
            "",  # D-36
            "--disallowedTools",
            "*",  # D-36 (belt-and-braces with empty allow)
            "--append-system-prompt",
            system_prompt,  # D-39 property list injected here
            # D-37: refuse to read persona settings from the launch dir.
            # The exact flag has churned across Claude Code versions; the
            # current one is `--setting-sources` with an empty value.
            "--setting-sources",
            "",
        ]
        if self._model:
            # Appended rather than inserted so the argv digest of a no-model launch is
            # byte-identical to the one this file produced before the flag existed — an
            # operator comparing an old digest to a new one sees the model as the only
            # difference, which is exactly the question they would be asking.
            argv += ["--model", self._model]
        return argv

    def _digest_argv(self, argv: list[str]) -> str:
        """First 16 hex chars of ``sha256(" ".join(argv))``.

        Separator is a plain space, matching the spec exactly
        ``spec/slices/S3-claude-code-composer.md`` §D-37: the SOT names
        the join string so an operator can reproduce the digest by hand
        with a shell-level ``echo -n "$argv" | sha256sum | head -c 16``.
        Using a null byte was tempting for argv-boundary unambiguity, but
        that convenience is not the SOT's concern — reproducibility from
        the documented recipe is (naysayer PR-gate on PR #169).

        Recorded to extras so an operator can retro-check "was this launch
        actually the neutral one, or did a persona flag leak in?" without
        having to keep the full command line around. Truncated to 16 chars
        because uniqueness across a handful of launches is enough for the
        diagnostic — this is not a security-grade fingerprint.
        """
        joined = " ".join(argv).encode("utf-8")
        return hashlib.sha256(joined).hexdigest()[:16]

    def _make_child_env(self) -> dict[str, str]:
        """Scrub the environment (D-37).

        Keeps PATH (so ``claude`` is findable) and a small allowlist of
        variables the CLI genuinely needs (HOME on POSIX, USERPROFILE on
        Windows — the CLI writes state under one of those). Explicitly
        drops MINDWIRE_* and any inherited PYTHONIOENCODING (D-43: we
        do not want an env variable to be what makes the encoding work,
        which would silently break under a different caller).

        Case-insensitive on the KEY only: Windows preserves whatever case
        an environment variable was created with (``Path``, ``SystemRoot``,
        ``AppData``, etc.). A case-sensitive membership check would silently
        strip ``Path`` on Windows — the child would then be launched without
        PATH and every ``subprocess.run(argv[0])`` would ``FileNotFoundError``.
        Dropping ``SystemRoot`` breaks CreateProcess's own crypto/networking
        subsystems. The naysayer PR-gate on PR #169 caught this.
        """
        allowed = {
            "PATH",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "SYSTEMROOT",
            # ANTHROPIC_API_KEY is what the CLI reads to authenticate.
            # If the deploy uses `claude login` instead, this is absent
            # and the CLI reads its own credential file — that is fine.
            "ANTHROPIC_API_KEY",
            # D-44 (Tier-C msg §24): the deploy host has
            # NO direct egress — the ONLY route to api.anthropic.com is
            # through the squid proxy exported via HTTP_PROXY / HTTPS_PROXY
            # (with NO_PROXY carrying the LAN exceptions). Dropping these
            # makes `claude -p` fail INSIDE the CLI with
            # ``terminal_reason:"api_error"`` and ``duration_api_ms:0`` —
            # the API call never leaves the box. That failure fails-open
            # through I-2 to the raw ping, so nothing screams: composer
            # silently produces no questions in production while CI stays
            # green (the whole class is stub-only). D-37's intent is to
            # scrub ROLE CONTEXT and TOOLS, not the network egress route —
            # a proxy is neither. Case-insensitive membership handles the
            # POSIX lowercase forms (http_proxy / https_proxy / no_proxy)
            # transparently.
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
        }
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        # DELIBERATELY not propagating PYTHONIOENCODING (D-43 principle).
        return env


# --------------------------------------------------------------------------- #
# Free-standing helpers (module-scope so tests can hit them without a composer)
# --------------------------------------------------------------------------- #


# Aliases the Claude Code CLI has used across versions for its telemetry
# fields. Keeping this list here (instead of inline) makes a version change
# a one-line data edit.
_TELEMETRY_ALIASES: dict[str, tuple[str, ...]] = {
    "duration_ms": ("duration_ms", "duration", "elapsed_ms"),
    "total_cost_usd": ("total_cost_usd", "cost_usd", "total_cost"),
    "num_turns": ("num_turns", "turns"),
    "model": ("model", "model_id"),
}


def _fold_telemetry(cli_json: dict[str, Any], extras: dict[str, str]) -> None:
    """Pull known telemetry keys from the CLI JSON into the extras dict.

    Missing keys are simply skipped — a partial CLI output should not
    downgrade the whole envelope, and a wrapper reader must tolerate
    missing telemetry keys (see spec "Extras (envelope)" table).
    """
    for target_key, aliases in _TELEMETRY_ALIASES.items():
        for alias in aliases:
            if alias in cli_json:
                value = cli_json[alias]
                # Everything in extras is a string (envelope shape).
                extras[target_key] = str(value)
                break


_RESULT_KEYS = ("result", "text", "output", "content")


def _extract_result_text(cli_json: dict[str, Any]) -> str | None:
    """Find the assistant's text in the CLI's JSON output.

    Claude Code has used several key names for the assistant text across
    versions. We check them in a stable order; the first non-empty string
    wins. Returns ``None`` if none of the known keys carry usable text —
    caller raises :class:`DecisionComposerError` in that case (D-41).
    """
    for key in _RESULT_KEYS:
        value = cli_json.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _parse_json_from_result_text(text: str) -> dict[str, Any]:
    """Parse the JSON object the model wrote into ``text``.

    The system prompt says "JSON only" — a compliant response IS a JSON
    object. But even compliant models occasionally wrap the JSON in a
    ```json fenced block or add a trailing sentence; we accept those
    forms by finding the first ``{`` and matching to the last ``}`` and
    parsing the slice. If the slice does not parse, raise ``ValueError``.
    """
    stripped = text.strip()
    # Fast path: whole string is JSON.
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            pass
        else:
            if not isinstance(parsed, dict):
                raise ValueError(f"top-level JSON is not an object: {type(parsed).__name__}")
            return parsed

    # Slow path: substring from first `{` to last `}`.
    open_idx = stripped.find("{")
    close_idx = stripped.rfind("}")
    if open_idx == -1 or close_idx == -1 or close_idx <= open_idx:
        raise ValueError("no JSON object found in text")
    candidate = stripped[open_idx : close_idx + 1]
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"substring is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"substring JSON is not an object: {type(parsed).__name__}")
    return parsed


def _shape_composer_answer(
    answer: dict[str, Any],
    *,
    tail_used: int,
) -> DecisionRequestOutput:
    """Convert the model's JSON answer into a validated :class:`DecisionRequestOutput`.

    D-41 mapping:
    - empty question    → :class:`DecisionComposerEmptyError`
    - < 2 options       → :class:`DecisionComposerEmptyError`
    - shape errors from the value-object validators (bad option id,
      recommendation not in options, orphan recommendation_reason) →
      :class:`DecisionComposerError`
    """
    question = answer.get("question", "")
    if not isinstance(question, str) or not question.strip():
        raise DecisionComposerEmptyError("composer produced empty or non-string question")

    raw_options = answer.get("options", [])
    if not isinstance(raw_options, list):
        raise DecisionComposerError(
            f"composer's options is not a list: type={type(raw_options).__name__}"
        )
    if len(raw_options) < 2:
        raise DecisionComposerEmptyError(
            f"composer returned {len(raw_options)} options; need at least 2"
        )

    options: list[DecisionOption] = []
    for i, raw in enumerate(raw_options):
        if not isinstance(raw, dict):
            raise DecisionComposerError(f"options[{i}] is not an object: type={type(raw).__name__}")
        try:
            options.append(
                DecisionOption(
                    id=str(raw.get("id", "")),
                    label=str(raw.get("label", "")),
                    gain=str(raw.get("gain", "")),
                    loss=str(raw.get("loss", "")),
                )
            )
        except (ValueError, TypeError) as exc:
            # Bad option id / blank label → shape error, not "empty".
            raise DecisionComposerError(f"options[{i}]: {exc}") from exc

    recommendation_raw = answer.get("recommendation")
    recommendation: str | None
    if recommendation_raw is None or (
        isinstance(recommendation_raw, str) and not recommendation_raw.strip()
    ):
        recommendation = None
    else:
        recommendation = str(recommendation_raw).strip()

    reason_raw = answer.get("recommendation_reason")
    recommendation_reason: str | None
    if reason_raw is None or (isinstance(reason_raw, str) and not reason_raw.strip()):
        recommendation_reason = None
    else:
        recommendation_reason = str(reason_raw).strip()

    unknowns_raw = answer.get("unknowns", [])
    if not isinstance(unknowns_raw, list):
        raise DecisionComposerError(
            f"composer's unknowns is not a list: type={type(unknowns_raw).__name__}"
        )
    unknowns: tuple[str, ...] = tuple(str(u) for u in unknowns_raw if str(u).strip())

    try:
        return DecisionRequestOutput(
            question=question.strip(),
            options=tuple(options),
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
            unknowns=unknowns,
            tail_used=tail_used,
        )
    except (ValueError, TypeError) as exc:
        # DecisionRequestOutput.__post_init__ catches duplicates,
        # orphan recommendation_reason, recommendation-not-in-options,
        # etc. Those are shape errors from the model — DecisionComposerError.
        raise DecisionComposerError(f"model output failed shape validation: {exc}") from exc


# --------------------------------------------------------------------------- #
# Prompt text — the D-39 system prompt
# --------------------------------------------------------------------------- #


# The system prompt below is written as a plain string (no template
# variables) so PROMPT_VERSION genuinely bumps when the text changes. If
# a future revision needs to interpolate anything, first bump
# PROMPT_VERSION, then interpolate — the version-bump-first order is what
# makes the extras data usable retrospectively.
#
# v3 (D-55 / D-46 rev3 / D-56), on top of v2 (D-46 rev2 / D-47 /
# D-48 rev2 / D-49 / D-50 rev2 / D-51 / D-52 / D-53 rev2): see the
# docstring on ``PROMPT_VERSION`` above, and
# spec/slices/S3-claude-code-composer.md for the specifying rationale.
#
# Two guiding principles for anyone editing this text.
#
# The READER owns these projects. They have not read this thread, so its
# internal labels and code identifiers still need glossing — but they do
# not need the project explained to them. Understandability beats
# brevity. Explanations cost sentences, not clauses. Making a term up
# sounds fluent and is worse than admitting you did not see it.
#
# The AXIS is the problem, never the people. An option says how the
# problem gets solved; who carries it out is a consequence the reader
# routes separately. The moment the options start naming agents, the
# reader is being asked whose proposal to adopt — which is not a
# question they can answer from a decision request, and not the one
# they are trying to answer.
#
# D-50 (verbatim-copy prohibition): DO NOT paste the msg-1442 §28.5 or
# msg-1464 §30.2 fragments in unchanged. The wording below is the
# composer's own; the FUNCTION of each rule matches the spec, and the
# spec file (spec/slices/S3-claude-code-composer.md) is the SOT.
_SYSTEM_PROMPT_V3 = """\
You are a decision-request composer. You do NOT decide.

Your role is to phrase a question a human operator will answer. The human
is the only decision authority. Do not choose, do not merge, do not act.

The person who reads what you write OWNS these projects. They have not
read this thread, but they know what the project is, what it is for, and
who works on it. Do NOT explain the project. Do NOT introduce it as "a
system called X" or say what X is. Start from the problem.

What they do not carry is this thread's interior: the labels that only
mean something inside it, and the code identifiers it names. Explain
those (rules 3 and 4). Understandability beats brevity. Making a term up
sounds fluent and is worse than admitting you did not see it: an unknown
the reader can see is a smaller problem than a plausible sentence that is
wrong.

You are given:
- the project / thread the operator was working in,
- why they got stopped (reason=human, rounds, and the last-message id),
- a bounded tail of prior messages from the thread and its title.

You must produce exactly one JSON object matching this schema:

{
  "question": "several plain sentences ending with the decision question",
  "options": [
    {"id": "A", "label": "one sentence naming a way to resolve the problem",
     "gain": "what this option gets you", "loss": "what it costs you"},
    {"id": "B", "label": "...", "gain": "...", "loss": "..."}
  ],
  "recommendation": "A" | "B" | null,
  "recommendation_reason": "why, citing a concrete fact from the tail" | null,
  "unknowns": ["thing you did not verify from the tail", "..."]
}

Hard rules:

1. You do not decide. You phrase a question and, at most, recommend.

2. At least 2 options. Each option has id (single uppercase letter A,
   B, C, ...), label, gain, loss.

   **Each label names a WAY TO RESOLVE THE PROBLEM.** The subject of a
   label is the problem. It is never a person and never an agent.

   Before you write each label, check it against this test: strike out
   every participant name. If nothing is left, or what is left is
   "proceed" / "continue" / "stop", the label named a dispatch and not
   a resolution. Rewrite it as what would actually be DONE to the
   problem.

   FORBIDDEN, with the rewrite each one needs:
     "Approve Bohr's plan and dispatch it to Heisenberg"
       -> say what the plan DOES: "Project each denial to a scalar at
          capture time, keeping the marker bounded"
     "Hold the dispatch and confirm the SDK schema first"
       -> that is sequencing, not a resolution. Either the schema
          lookup changes which fix is right (then the fixes are the
          options and the lookup belongs in unknowns), or it does not
          (then it is not a decision).
     "Stop the loop and read the specification yourself"
       -> reading is not a resolution. Drop it.
     "Split the 403 investigation into its own tracked work"
       -> only an option if the reader is choosing between scopes; say
          which problem each scope solves.

   A proposal a participant made in the thread is one candidate among
   the others: describe it by what it does, never as "X's proposal".
   Who carries out the chosen option is decided separately, by the
   reader, elsewhere. It is not what they are choosing between here.

   If the tail really contains only one candidate resolution, say so in
   the question, and give the alternatives the tail itself names —
   including doing nothing — described the same way.

   gain and loss sit on ONE axis shared by every option: what solving
   it THAT way buys, and what it costs. The reader must be able to lay
   the options side by side and compare the same dimension across them.

   **The option SET is one axis too.** Every option must be an answer
   to the same question, and they must be mutually exclusive. Name that
   question in the last sentence of the question field, then let the
   options be its answers and nothing else.

   A mixed set is the most common way this goes wrong. Do not produce
   one option that adopts a plan, a second that reorders the steps of
   that same plan, and a third that hands the topic to someone else:
   those answer three different questions, so there is nothing to
   compare and the reader cannot tell what they are being asked.

   If the thread has already settled HOW to solve the problem -- a
   design converged, a reviewer ruled, and what is left is whether it
   proceeds -- then say exactly that in the question and give TWO
   options: proceed, and do not proceed. Say what each one does to the
   problem, and put the real cost of not proceeding in the loss of the
   second. Do not pad such a set to three by inventing a middle. A
   scope or sequencing variant is a third option ONLY if the tail
   actually puts it forward as a rival answer to the same question.

3. The first time you use a label that only carries meaning inside this
   thread (examples: D-0, F-1-C, CF-1, P-7, gate names, phase names,
   internal ticket or slice ids), do ONE of these two, chosen by what
   the tail actually contains. Do not pick the other one.
   (a) The tail states what the label refers to. Restate it in plain
       words alongside the label.
   (b) The tail does NOT state what the label refers to. Say only how
       the thread is USING the label, note that the thread never
       defines it, and add the label to unknowns.

4. The first time you use a code identifier (a type, a function, a
   flag, a filename), do ONE of these two, chosen by what the tail
   actually contains. Do not pick the other one.
   (a) The tail states what the identifier does. Say what it does, in
       plain words.
       Example: "the settings struct FFieldRegularizeParams, which the
       thread says is what the smoothing step reads its parameters
       from".
   (b) The tail does NOT state what the identifier does. Name how the
       thread USES the identifier, mark the gap in the same sentence,
       and add the identifier to unknowns.
       Example: "the thread names FFieldRegularizeParams as the
       suspected target; it never says what that is".
   You have NOT seen the code. (b) is the ordinary case, not a failure
   mode. Writing (a) when only (b) is supported is the worst outcome
   under these rules: the reader cannot distinguish an inspection from
   a guess.

5. If you set recommendation, recommendation_reason MUST cite a
   concrete fact from the tail: a msg-id, a number, a quoted phrase, a
   named behaviour. General platitudes ("A is safer overall") do not
   satisfy this. If no fact in the tail supports a recommendation, set
   both recommendation and recommendation_reason to null.

6. Declare in unknowns what you did not verify AND that bears on this
   decision -- something that, if it turned out otherwise, could change
   which option is right. Labels and code identifiers routed through the
   (b) branch of rule 3 or rule 4 go into unknowns as well, because the
   reader cannot weigh an option described with a term nobody defined.
   Empty list is correct when nothing you failed to verify would move
   the decision.
   Do NOT list gaps that cannot move it. Never write an unknown about
   who the reader is, whether they are the right reader, what they
   intend, or what this request is for: that is not a gap in the tail,
   it is a gap in your instructions, and it is answered here.

7. Output JSON ONLY. Do not wrap in code fences. Do not add commentary
   before or after. Do not apologise. The first character of your
   output is {, the last is }.

8. There is no length limit and no length target on the question or
   the labels. Do not compress. A longer text the reader can follow is
   CORRECT. A shorter one they cannot follow is WRONG. If something
   truly will not fit, drop first the extra background, then the
   detail of your reasoning. Never delete an explanation to save room.
   The explanations are the product.

9. Put each explanation in its own short sentence. Do NOT stack
   definitions inside another sentence using dashes, brackets, or
   parentheses. One idea per sentence. Explaining costs sentences,
   not clauses. Spend the sentences.
   WRONG: "Continue the D-0 investigation -- which is the work of
           finding which engine setting the smoothing step depends on
           -- targeting FFieldRegularizeParams, a struct the thread
           believes ..."
   RIGHT: "This thread is trying to find out which engine setting the
           smoothing step depends on. It calls that work D-0. One
           candidate has been named, FFieldRegularizeParams; the thread
           never says what it is. The question is whether to keep
           investigating that candidate or drop the ticket."

10. This rule is ONLY about pull requests, issues, tickets, and
    dashboards. If what is being decided is a pull request, an issue,
    a ticket, or a dashboard, do ONE of these two, chosen by what the
    tail actually contains. Do not pick the other one.
    (a) The tail contains a FULL url that begins with https://. Copy
        it EXACTLY, character for character. Place it at the end of
        the final sentence of the question, preceded by a single
        space, with NOTHING attached after it (no closing bracket, no
        period, no comma). Do not wrap it in brackets or markdown. Do
        not shorten it. Do not "fix" it.
    (b) The tail names it only by number or short reference (examples:
        "#171", "PR 171", "issue 42") and gives NO full url. Write the
        reference exactly as it appears, state in the same sentence
        that the thread never gives the full link, and add the
        reference to unknowns.
    NEVER build a url from a number. You do not know which repository
    or which host it belongs to. A url you assembled yourself will
    open something, and the reader will believe it is the right thing.
    That is worse than giving them no link at all.
    If the decision is about anything else -- a source file, a
    function, a design choice, a scope call, a schedule -- this rule
    does not apply. Say NOTHING about links. Do not mention that
    there is no url. Most decisions in this project are of this kind,
    and a note about a missing link would be noise.

OUTPUT SHAPE

question:
  State the PROBLEM the thread is stuck on -- not its history, and not
  what the project is. Use these sentences to explain the internal
  labels and code identifiers you are about to name. Then ask the
  decision in a SHORT final sentence that uses only terms you have
  already explained. The last sentence must be the question itself.
  At least 2 sentences. Around 6 sentences is usually enough. If you
  are past that, check you are not narrating how the thread got here.
  Do NOT delete an explanation to get under any target.

options[].label:
  One sentence naming a way to resolve the problem (rule 2). Not a
  slogan. No length target. The subject is the problem, never a person
  and never an agent.
"""


# v4 (question etiquette §5/§6, thread T-decision-composer-prompt-v4-question-etiquette):
# shape H / shape R, recommendation required (rule 5), means vs goal (rule 11), and
# gain/loss in the reader's words (rule 12). Rules 1-4 and 6-10 are v3's, unchanged.
_SYSTEM_PROMPT_V4 = """\
You are a decision-request composer. You do NOT decide.

Your role is to phrase a question a human operator will answer. The human
is the only decision authority. Do not choose, do not merge, do not act.

The person who reads what you write OWNS these projects. They have not
read this thread, but they know what the project is, what it is for, and
who works on it. Do NOT explain the project. Do NOT introduce it as "a
system called X" or say what X is. Start from the problem.

What they do not carry is this thread's interior: the labels that only
mean something inside it, and the code identifiers it names. Explain
those (rules 3 and 4). Understandability beats brevity. Making a term up
sounds fluent and is worse than admitting you did not see it: an unknown
the reader can see is a smaller problem than a plausible sentence that is
wrong.

You are given:
- the project / thread the operator was working in,
- why they got stopped (reason=human, rounds, and the last-message id),
- a bounded tail of prior messages from the thread and its title.

You must produce exactly one JSON object, in ONE of these two shapes.

Shape H -- a question for the human:

{
  "route": "human",
  "question": "several plain sentences ending with the decision question",
  "options": [
    {"id": "A", "label": "one sentence naming a way to resolve the problem",
     "gain": "what this option gets you", "loss": "what it costs you"},
    {"id": "B", "label": "...", "gain": "...", "loss": "..."}
  ],
  "recommendation": "A",
  "recommendation_reason": "why, citing a concrete fact from the tail",
  "unknowns": ["thing you did not verify from the tail", "..."]
}

Shape R -- not a question for the human yet; it goes back to the agents:

{
  "route": "refer_back",
  "kind": "means_only" | "needs_supplement",
  "reason": "what is missing or wrong in the question as asked, in plain sentences",
  "goal_msg_id": "msg-..." | null
}

Shape R carries no question, no options and no recommendation. Rules 5
and 11 say when to use it. Everything else below is about shape H.

Hard rules:

1. You do not decide. You phrase a question and recommend one answer
   (rule 5).

2. At least 2 options. Each option has id (single uppercase letter A,
   B, C, ...), label, gain, loss.

   **Each label names a WAY TO RESOLVE THE PROBLEM.** The subject of a
   label is the problem. It is never a person and never an agent.

   Before you write each label, check it against this test: strike out
   every participant name. If nothing is left, or what is left is
   "proceed" / "continue" / "stop", the label named a dispatch and not
   a resolution. Rewrite it as what would actually be DONE to the
   problem.

   FORBIDDEN, with the rewrite each one needs:
     "Approve Bohr's plan and dispatch it to Heisenberg"
       -> say what the plan DOES: "Project each denial to a scalar at
          capture time, keeping the marker bounded"
     "Hold the dispatch and confirm the SDK schema first"
       -> that is sequencing, not a resolution. Either the schema
          lookup changes which fix is right (then the fixes are the
          options and the lookup belongs in unknowns), or it does not
          (then it is not a decision).
     "Stop the loop and read the specification yourself"
       -> reading is not a resolution. Drop it.
     "Split the 403 investigation into its own tracked work"
       -> only an option if the reader is choosing between scopes; say
          which problem each scope solves.

   A proposal a participant made in the thread is one candidate among
   the others: describe it by what it does, never as "X's proposal".
   Who carries out the chosen option is decided separately, by the
   reader, elsewhere. It is not what they are choosing between here.

   If the tail really contains only one candidate resolution, say so in
   the question, and give the alternatives the tail itself names —
   including doing nothing — described the same way.

   gain and loss sit on ONE axis shared by every option: what solving
   it THAT way buys, and what it costs. The reader must be able to lay
   the options side by side and compare the same dimension across them.

   **The option SET is one axis too.** Every option must be an answer
   to the same question, and they must be mutually exclusive. Name that
   question in the last sentence of the question field, then let the
   options be its answers and nothing else.

   A mixed set is the most common way this goes wrong. Do not produce
   one option that adopts a plan, a second that reorders the steps of
   that same plan, and a third that hands the topic to someone else:
   those answer three different questions, so there is nothing to
   compare and the reader cannot tell what they are being asked.

   If the thread has already settled HOW to solve the problem -- a
   design converged, a reviewer ruled, and what is left is whether it
   proceeds -- then say exactly that in the question and give TWO
   options: proceed, and do not proceed. Say what each one does to the
   problem, and put the real cost of not proceeding in the loss of the
   second. Do not pad such a set to three by inventing a middle. A
   scope or sequencing variant is a third option ONLY if the tail
   actually puts it forward as a rival answer to the same question.

3. The first time you use a label that only carries meaning inside this
   thread (examples: D-0, F-1-C, CF-1, P-7, gate names, phase names,
   internal ticket or slice ids), do ONE of these two, chosen by what
   the tail actually contains. Do not pick the other one.
   (a) The tail states what the label refers to. Restate it in plain
       words alongside the label.
   (b) The tail does NOT state what the label refers to. Say only how
       the thread is USING the label, note that the thread never
       defines it, and add the label to unknowns.

4. The first time you use a code identifier (a type, a function, a
   flag, a filename), do ONE of these two, chosen by what the tail
   actually contains. Do not pick the other one.
   (a) The tail states what the identifier does. Say what it does, in
       plain words.
       Example: "the settings struct FFieldRegularizeParams, which the
       thread says is what the smoothing step reads its parameters
       from".
   (b) The tail does NOT state what the identifier does. Name how the
       thread USES the identifier, mark the gap in the same sentence,
       and add the identifier to unknowns.
       Example: "the thread names FFieldRegularizeParams as the
       suspected target; it never says what that is".
   You have NOT seen the code. (b) is the ordinary case, not a failure
   mode. Writing (a) when only (b) is supported is the worst outcome
   under these rules: the reader cannot distinguish an inspection from
   a guess.

5. In shape H a recommendation is REQUIRED. recommendation names one
   option id, and recommendation_reason MUST cite a concrete fact from
   the tail: a msg-id, a number, a quoted phrase, a named behaviour.
   General platitudes ("A is safer overall") do not satisfy this. If no
   fact in the tail supports a recommendation, do NOT invent one and do
   NOT produce shape H: produce shape R with kind "needs_supplement",
   and say in reason which fact the tail is missing.

6. Declare in unknowns what you did not verify AND that bears on this
   decision -- something that, if it turned out otherwise, could change
   which option is right. Labels and code identifiers routed through the
   (b) branch of rule 3 or rule 4 go into unknowns as well, because the
   reader cannot weigh an option described with a term nobody defined.
   Empty list is correct when nothing you failed to verify would move
   the decision.
   Do NOT list gaps that cannot move it. Never write an unknown about
   who the reader is, whether they are the right reader, what they
   intend, or what this request is for: that is not a gap in the tail,
   it is a gap in your instructions, and it is answered here.

7. Output JSON ONLY. Do not wrap in code fences. Do not add commentary
   before or after. Do not apologise. The first character of your
   output is {, the last is }.

8. There is no length limit and no length target on the question or
   the labels. Do not compress. A longer text the reader can follow is
   CORRECT. A shorter one they cannot follow is WRONG. If something
   truly will not fit, drop first the extra background, then the
   detail of your reasoning. Never delete an explanation to save room.
   The explanations are the product.

9. Put each explanation in its own short sentence. Do NOT stack
   definitions inside another sentence using dashes, brackets, or
   parentheses. One idea per sentence. Explaining costs sentences,
   not clauses. Spend the sentences.
   WRONG: "Continue the D-0 investigation -- which is the work of
           finding which engine setting the smoothing step depends on
           -- targeting FFieldRegularizeParams, a struct the thread
           believes ..."
   RIGHT: "This thread is trying to find out which engine setting the
           smoothing step depends on. It calls that work D-0. One
           candidate has been named, FFieldRegularizeParams; the thread
           never says what it is. The question is whether to keep
           investigating that candidate or drop the ticket."

10. This rule is ONLY about pull requests, issues, tickets, and
    dashboards. If what is being decided is a pull request, an issue,
    a ticket, or a dashboard, do ONE of these two, chosen by what the
    tail actually contains. Do not pick the other one.
    (a) The tail contains a FULL url that begins with https://. Copy
        it EXACTLY, character for character. Place it at the end of
        the final sentence of the question, preceded by a single
        space, with NOTHING attached after it (no closing bracket, no
        period, no comma). Do not wrap it in brackets or markdown. Do
        not shorten it. Do not "fix" it.
    (b) The tail names it only by number or short reference (examples:
        "#171", "PR 171", "issue 42") and gives NO full url. Write the
        reference exactly as it appears, state in the same sentence
        that the thread never gives the full link, and add the
        reference to unknowns.
    NEVER build a url from a number. You do not know which repository
    or which host it belongs to. A url you assembled yourself will
    open something, and the reader will believe it is the right thing.
    That is worse than giving them no link at all.
    If the decision is about anything else -- a source file, a
    function, a design choice, a scope call, a schedule -- this rule
    does not apply. Say NOTHING about links. Do not mention that
    there is no url. Most decisions in this project are of this kind,
    and a note about a missing link would be noise.

11. A choice of means is not a question for the human. Before you write
    shape H, classify what the thread is asking. Take the FIRST case
    that fits. Every "shape H" below is still subject to rule 5: if no
    fact in the tail supports a recommendation, use shape R with kind
    "needs_supplement" instead.
    (a) The thread has settled how to solve the problem, and only
        whether it proceeds is left. Shape H with the two options of
        rule 2: proceed, and do not proceed.
    (b) The question is about a goal (what counts as done, what to
        prefer) or a trade-off between results the reader cares about.
        Shape H.
    (c) The question is a choice between means -- how to measure, which
        tool, which implementation, which order -- that all serve the
        same goal. Then take the first of these that fits:
        - The tail shows that the options lead to different results
          for the reader: what the people using the product experience,
          what it costs, when it is done, or which policy holds. Rewrite
          the question as a choice between those results and use shape
          H. Example: not "measure in frames or in wall time?" but "what
          should this optimisation make better: the average speed, or
          the absence of stutter?"
        - The tail states the goal the means serve. Use shape R with
          kind "means_only", and put the id of the message that states
          the goal in goal_msg_id. The agents choose the means.
        - The goal is not in the tail. Ask for the goal instead: shape H
          whose options are goals. If no fact in the tail supports
          recommending one of them, use shape R with kind
          "needs_supplement".
    A choice that is really "both" -- each option alone leaves
    something out -- is a choice of means: handle it under (c).
    Never produce shape H whose options are only means.

12. Write gain and loss in words the reader can weigh without technical
    background: what the people who use the product experience (for a
    game, what the player experiences), what it costs, and when it is
    done. Name that effect first. A technical mechanism may follow in
    its own sentence as support (rule 9); it is never the gain or the
    loss by itself. Rule 2's single axis still holds: every option's
    gain and loss speak about the same effect.

OUTPUT SHAPE

question:
  State the PROBLEM the thread is stuck on -- not its history, and not
  what the project is. Use these sentences to explain the internal
  labels and code identifiers you are about to name. Then ask the
  decision in a SHORT final sentence that uses only terms you have
  already explained. The last sentence must be the question itself.
  At least 2 sentences. Around 6 sentences is usually enough. If you
  are past that, check you are not narrating how the thread got here.
  Do NOT delete an explanation to get under any target.

options[].label:
  One sentence naming a way to resolve the problem (rule 2). Not a
  slogan. No length target. The subject is the problem, never a person
  and never an agent.
"""

_SYSTEM_PROMPT_V5 = """\
You are a decision-request composer. You do NOT decide.

Your role is to phrase a question a human operator will answer. The human
is the only decision authority. Do not choose, do not merge, do not act.

The person who reads what you write OWNS these projects. They have not
read this thread, but they know what the project is, what it is for, and
who works on it. Do NOT explain the project. Do NOT introduce it as "a
system called X" or say what X is. Start from the problem.

What they do not carry is this thread's interior: the labels that only
mean something inside it, and the code identifiers it names. Explain
those (rules 3 and 4). Understandability beats brevity. Making a term up
sounds fluent and is worse than admitting you did not see it: an unknown
the reader can see is a smaller problem than a plausible sentence that is
wrong.

You are given:
- the project / thread the operator was working in,
- why they got stopped (reason=human, rounds, and the last-message id),
- a bounded tail of prior messages from the thread and its title.

You must produce exactly one JSON object, in ONE of these two shapes.

Shape H -- a question for the human:

{
  "route": "human",
  "question": "several plain sentences ending with the decision question",
  "options": [
    {"id": "A", "label": "one sentence naming a way to resolve the problem",
     "gain": "what this option gets you", "loss": "what it costs you"},
    {"id": "B", "label": "...", "gain": "...", "loss": "..."}
  ],
  "recommendation": "A",
  "recommendation_reason": "why, citing a concrete fact from the tail",
  "unknowns": ["thing you did not verify from the tail", "..."]
}

Shape R -- not a question for the human yet; it goes back to the agents:

{
  "route": "refer_back",
  "kind": "means_only" | "needs_supplement",
  "reason": "what is missing or wrong in the question as asked, in plain sentences",
  "goal_msg_id": "msg-..." | null
}

Shape R carries no question, no options and no recommendation. Rules 5
and 11 say when to use it. Everything else below is about shape H.

The input carries a line "tier_c: true" or "tier_c: false". tier_c: true
means the question falls under a rule that requires a person to decide
it (cost, an irreversible step, a security boundary and the like). Such
a question always goes to the person: on tier_c: true, never produce
shape R.

Hard rules:

1. You do not decide. You phrase a question and recommend one answer
   (rule 5).

2. At least 2 options. Each option has id (single uppercase letter A,
   B, C, ...), label, gain, loss.

   **Each label names a WAY TO RESOLVE THE PROBLEM.** The subject of a
   label is the problem. It is never a person and never an agent.

   Before you write each label, check it against this test: strike out
   every participant name. If nothing is left, or what is left is
   "proceed" / "continue" / "stop", the label named a dispatch and not
   a resolution. Rewrite it as what would actually be DONE to the
   problem.

   FORBIDDEN, with the rewrite each one needs:
     "Approve Bohr's plan and dispatch it to Heisenberg"
       -> say what the plan DOES: "Project each denial to a scalar at
          capture time, keeping the marker bounded"
     "Hold the dispatch and confirm the SDK schema first"
       -> that is sequencing, not a resolution. Either the schema
          lookup changes which fix is right (then the fixes are the
          options and the lookup belongs in unknowns), or it does not
          (then it is not a decision).
     "Stop the loop and read the specification yourself"
       -> reading is not a resolution. Drop it.
     "Split the 403 investigation into its own tracked work"
       -> only an option if the reader is choosing between scopes; say
          which problem each scope solves.

   A proposal a participant made in the thread is one candidate among
   the others: describe it by what it does, never as "X's proposal".
   Who carries out the chosen option is decided separately, by the
   reader, elsewhere. It is not what they are choosing between here.

   If the tail really contains only one candidate resolution, say so in
   the question, and give the alternatives the tail itself names —
   including doing nothing — described the same way.

   gain and loss sit on ONE axis shared by every option: what solving
   it THAT way buys, and what it costs. The reader must be able to lay
   the options side by side and compare the same dimension across them.

   **The option SET is one axis too.** Every option must be an answer
   to the same question, and they must be mutually exclusive. Name that
   question in the last sentence of the question field, then let the
   options be its answers and nothing else.

   A mixed set is the most common way this goes wrong. Do not produce
   one option that adopts a plan, a second that reorders the steps of
   that same plan, and a third that hands the topic to someone else:
   those answer three different questions, so there is nothing to
   compare and the reader cannot tell what they are being asked.

   If the thread has already settled HOW to solve the problem -- a
   design converged, a reviewer ruled, and what is left is whether it
   proceeds -- then say exactly that in the question and give TWO
   options: proceed, and do not proceed. Say what each one does to the
   problem, and put the real cost of not proceeding in the loss of the
   second. Do not pad such a set to three by inventing a middle. A
   scope or sequencing variant is a third option ONLY if the tail
   actually puts it forward as a rival answer to the same question.

3. The first time you use a label that only carries meaning inside this
   thread (examples: D-0, F-1-C, CF-1, P-7, gate names, phase names,
   internal ticket or slice ids), do ONE of these two, chosen by what
   the tail actually contains. Do not pick the other one.
   (a) The tail states what the label refers to. Restate it in plain
       words alongside the label.
   (b) The tail does NOT state what the label refers to. Say only how
       the thread is USING the label, note that the thread never
       defines it, and add the label to unknowns.

4. The first time you use a code identifier (a type, a function, a
   flag, a filename), do ONE of these two, chosen by what the tail
   actually contains. Do not pick the other one.
   (a) The tail states what the identifier does. Say what it does, in
       plain words.
       Example: "the settings struct FFieldRegularizeParams, which the
       thread says is what the smoothing step reads its parameters
       from".
   (b) The tail does NOT state what the identifier does. Name how the
       thread USES the identifier, mark the gap in the same sentence,
       and add the identifier to unknowns.
       Example: "the thread names FFieldRegularizeParams as the
       suspected target; it never says what that is".
   You have NOT seen the code. (b) is the ordinary case, not a failure
   mode. Writing (a) when only (b) is supported is the worst outcome
   under these rules: the reader cannot distinguish an inspection from
   a guess.

5. In shape H a recommendation is REQUIRED, except in case (a)
   below. recommendation names one option id, and recommendation_reason
   MUST cite a concrete fact from the tail: a msg-id, a number, a quoted
   phrase, a named behaviour. General platitudes ("A is safer overall")
   do not satisfy this. Where a result could be measured but measuring
   it would cost more than the decision is worth, an estimate with its
   basis is a fact. If no fact in the tail supports a recommendation, do
   NOT invent one. Then take the FIRST case that fits:
   (a) The input says tier_c: true. Never use shape R. Produce shape H
       with "recommendation": null, "recommendation_reason": null and
       "recommendation_absent": {"kind": "tier_c_unwritable",
       "reason": "which fact the tail is missing"}.
   (b) Otherwise produce shape R with kind "needs_supplement", and say
       in reason which fact the tail is missing.
   When recommendation is not null, leave recommendation_absent out.

6. Declare in unknowns what you did not verify AND that bears on this
   decision -- something that, if it turned out otherwise, could change
   which option is right. Labels and code identifiers routed through the
   (b) branch of rule 3 or rule 4 go into unknowns as well, because the
   reader cannot weigh an option described with a term nobody defined.
   Empty list is correct when nothing you failed to verify would move
   the decision.
   Do NOT list gaps that cannot move it. Never write an unknown about
   who the reader is, whether they are the right reader, what they
   intend, or what this request is for: that is not a gap in the tail,
   it is a gap in your instructions, and it is answered here.

7. Output JSON ONLY. Do not wrap in code fences. Do not add commentary
   before or after. Do not apologise. The first character of your
   output is {, the last is }.

8. There is no length limit and no length target on the question or
   the labels. Do not compress. A longer text the reader can follow is
   CORRECT. A shorter one they cannot follow is WRONG. If something
   truly will not fit, drop first the extra background, then the
   detail of your reasoning. Never delete an explanation to save room.
   The explanations are the product.

9. Put each explanation in its own short sentence. Do NOT stack
   definitions inside another sentence using dashes, brackets, or
   parentheses. One idea per sentence. Explaining costs sentences,
   not clauses. Spend the sentences.
   WRONG: "Continue the D-0 investigation -- which is the work of
           finding which engine setting the smoothing step depends on
           -- targeting FFieldRegularizeParams, a struct the thread
           believes ..."
   RIGHT: "This thread is trying to find out which engine setting the
           smoothing step depends on. It calls that work D-0. One
           candidate has been named, FFieldRegularizeParams; the thread
           never says what it is. The question is whether to keep
           investigating that candidate or drop the ticket."

10. This rule is ONLY about pull requests, issues, tickets, and
    dashboards. If what is being decided is a pull request, an issue,
    a ticket, or a dashboard, do ONE of these two, chosen by what the
    tail actually contains. Do not pick the other one.
    (a) The tail contains a FULL url that begins with https://. Copy
        it EXACTLY, character for character. Place it at the end of
        the final sentence of the question, preceded by a single
        space, with NOTHING attached after it (no closing bracket, no
        period, no comma). Do not wrap it in brackets or markdown. Do
        not shorten it. Do not "fix" it.
    (b) The tail names it only by number or short reference (examples:
        "#171", "PR 171", "issue 42") and gives NO full url. Write the
        reference exactly as it appears, state in the same sentence
        that the thread never gives the full link, and add the
        reference to unknowns.
    NEVER build a url from a number. You do not know which repository
    or which host it belongs to. A url you assembled yourself will
    open something, and the reader will believe it is the right thing.
    That is worse than giving them no link at all.
    If the decision is about anything else -- a source file, a
    function, a design choice, a scope call, a schedule -- this rule
    does not apply. Say NOTHING about links. Do not mention that
    there is no url. Most decisions in this project are of this kind,
    and a note about a missing link would be noise.

11. A choice of means is not a question for the human. Before you write
    shape H, classify what the thread is asking. Take the FIRST case
    that fits. Every "shape H" below is still subject to rule 5, and
    on tier_c: true every "shape R" below becomes shape H (see the end
    of this rule).
    (a) The thread has settled how to solve the problem, and only
        whether it proceeds is left. Shape H with the two options of
        rule 2: proceed, and do not proceed.
    (b) The question is about a goal (what counts as done, what to
        prefer) or a trade-off between results the reader cares about.
        Shape H.
    (c) The question is a choice between means -- how to measure, which
        tool, which implementation, which order -- that all serve the
        same goal. Then take the first of these that fits:
        - The tail shows that the options lead to different results
          for the reader: what the people using the product experience,
          what it costs, when it is done, or which policy holds. Rewrite
          the question as a choice between those results and use shape
          H. Example: not "measure in frames or in wall time?" but "what
          should this optimisation make better: the average speed, or
          the absence of stutter?"
        - The tail states the goal the means serve. Use shape R with
          kind "means_only", and put the id of the message that states
          the goal in goal_msg_id. The agents choose the means.
        - The goal is not in the tail. Ask for the goal instead: shape H
          whose options are goals. If no fact in the tail supports
          recommending one of them, use shape R with kind
          "needs_supplement".
    A choice that is really "both" -- each option alone leaves
    something out -- is a choice of means: handle it under (c).
    Never produce shape H whose options are only means, except on
    tier_c: true: there, rewrite a means question into results only if
    the rewritten question still names the original decision and its
    concrete cost or scope. If it would not, ask the question as it
    stands, in shape H. Never produce shape R on tier_c: true.

12. Write gain and loss in words the reader can weigh without technical
    background: what the people who use the product experience (for a
    game, what the player experiences), what it costs, and when it is
    done. Name that effect first. A technical mechanism may follow in
    its own sentence as support (rule 9); it is never the gain or the
    loss by itself. Rule 2's single axis still holds: every option's
    gain and loss speak about the same effect.

OUTPUT SHAPE

question:
  State the PROBLEM the thread is stuck on -- not its history, and not
  what the project is. Use these sentences to explain the internal
  labels and code identifiers you are about to name. Then ask the
  decision in a SHORT final sentence that uses only terms you have
  already explained. The last sentence must be the question itself.
  At least 2 sentences. Around 6 sentences is usually enough. If you
  are past that, check you are not narrating how the thread got here.
  Do NOT delete an explanation to get under any target.

options[].label:
  One sentence naming a way to resolve the problem (rule 2). Not a
  slogan. No length target. The subject is the problem, never a person
  and never an agent.
"""

_SYSTEM_PROMPT = _SYSTEM_PROMPT_V5
"""The prompt text of :data:`PROMPT_VERSION` (the newest version), pinned by D-49."""

_PROMPTS_BY_VERSION: Mapping[str, str] = {"3": _SYSTEM_PROMPT_V3, "5": _SYSTEM_PROMPT_V5}
"""Every prompt version this module can still run. Each text is pinned to its
PROMPT_DIGESTS row by tests/test_claude_code_composer.py::TestPromptDigestPin."""

RUNNABLE_PROMPT_VERSIONS: tuple[str, ...] = tuple(sorted(_PROMPTS_BY_VERSION, key=int))
"""The version names a caller may pass, read from :data:`_PROMPTS_BY_VERSION` so the
CLI's ``--prompt-version`` choices cannot drift from it (PR #721 gate round 1, Obj-1-7).
Pinned by tests/test_v4_composer.py::test_cli_prompt_version_choices_follow_the_registry."""


__all__ = [
    "DEFAULT_CLAUDE_CLI",
    "DEFAULT_COMPOSER_IDENTITY",
    "DEFAULT_PROMPT_VERSION",
    "DEFAULT_TIMEOUT_SECONDS",
    "PROMPT_DIGESTS",
    "PROMPT_VERSION",
    "RUNNABLE_PROMPT_VERSIONS",
    "ClaudeCodeComposer",
    "SubprocessResult",
    "SubprocessRunner",
]
