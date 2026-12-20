"""``mindwire-compose-decision`` CLI.

The PowerShell sweep wrapper invokes this on each ``NEXT: human`` stop
(one call per ``reason:last_msg`` signature — the wrapper enforces the
dedup by consulting ``pending-decisions.json`` before spawning us; this
CLI is a pure stateless converter from a well-formed request to a
well-formed envelope).

Invariants this CLI is on the hook for:

- **I-2** — every failure inside the port raises a
  :class:`~.exceptions.DecisionComposerError` and the CLI turns it into
  an envelope with a non-``ok`` :class:`~.value_objects.ComposerStatus`
  and a populated ``error`` string. The CLI **never** exits non-zero
  because the composer failed; the wrapper's I-2 test (A-2) requires
  that a broken composer still leave the sweep's own notification path
  intact, which means an envelope must always come back on stdout.
  Only a *usage* error (bad JSON, unknown backend) exits non-zero — a
  usage error is a bug in the sweep, not a runtime failure of the
  composer, and it should stop the pipeline loudly.
- **I-4** — the CLI trusts the caller (the wrapper) about the bound on
  the tail. The input schema requires ``tail_requested`` and
  ``total_messages`` alongside ``tail``, and the value-object
  validator refuses a ``tail`` longer than ``tail_requested``. The
  wrapper cannot silently expand the tail without lying in the
  envelope, and a lie shows up in the ``omitted_count`` diagnostic.

The input JSON shape is fixed and versioned by ``schema_version``
(currently ``1``). An unknown ``schema_version`` is a usage error, not
a composer failure, because the caller and the callee must agree on the
shape before the composer runs.

Input schema (stdin, UTF-8, JSON):

    {
      "schema_version": 1,
      "project": "spirrow-voxelworld",
      "thread_id": "T-slope-extension-dead-mode",
      "last_msg_id": "msg-2582",
      "stop_reason": "human",
      "rounds": 3,
      "thread_title": "…",
      "tail_requested": 5,
      "total_messages": 45,
      "tail": [
        {"msg_id": "msg-2578", "author": "Bohr", "body": "…"},
        …
      ]
    }

Output: one JSON object (the envelope) on stdout. Exit code 0 for a
composed or failed-composer envelope; non-zero only for a usage error.

Slice S3 additions (see ``spec/slices/S3-claude-code-composer.md``):

- ``--backend claude-code`` — routes through
  :class:`~.claude_code.ClaudeCodeComposer`, which shells out to the
  Claude Code CLI under D-35..D-43 (headless subprocess, no tools, no
  role context inherited, explicit UTF-8 decode).
- ``--tail N`` — D-38 tail fetch: when non-zero, the CLI fetches ``N``
  tail messages via ``chatroom_get_thread`` before invoking the composer,
  overriding whatever ``tail`` array was in the input JSON. The wrapper
  passes its ``$DecisionComposerTailLimit`` here for
  ``--backend claude-code``; other backends keep the S2 payload-tail
  behaviour by leaving ``--tail 0``.
- ``--body-cap C`` — per-body character cap for tail rendering (default
  4000; D-38).
- ``--claude-cli`` / ``--cwd`` / ``--timeout-seconds`` — knobs for
  ``claude-code`` used by tests and pinned deployments.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from .attempt_runner import compose_attempt
from .claude_code import (
    DEFAULT_CLAUDE_CLI,
    DEFAULT_MODEL,
    DEFAULT_PROMPT_VERSION,
    DEFAULT_TIMEOUT_SECONDS,
    ClaudeCodeComposer,
)
from .compose_attempts import DEFAULT_ATTEMPT_DEADLINE
from .exceptions import (
    DecisionComposerEmptyError,
    DecisionComposerError,
    DecisionComposerReferredBackError,
    DecisionComposerTimeoutError,
)
from .ports import DecisionRequestComposer
from .recovery_contract import ComposeFailedDetail, ReferBackKind
from .stub import DEFAULT_STUB_IDENTITY, FailingStubComposer, StubComposer
from .v4_answer import (
    REFER_BACK_EXTRAS_KEYS,
    ReferBack,
    refer_back_diagnostic,
    substitute_for_tier_c,
)
from .value_objects import (
    ComposerStatus,
    DecisionRequestEnvelope,
    DecisionRequestInput,
    ThreadTailMessage,
)

if TYPE_CHECKING:
    from spirrow_mindwire.config import MindwireSettings
    from spirrow_mindwire.decider.questions import TierCRules

INPUT_SCHEMA_VERSION = 1

DEFAULT_TAIL_BODY_CAP = 4000
"""Per-body character cap for tail messages (D-38).

Applied to each individual message body BEFORE assembly into the child's
prompt (spec §D-38: "件数を減らす前に body を切る" — cap bodies before
reducing count). 4000 was picked with a 5-message tail in mind:
5 * 4000 = 20 000 chars worst case, well below any prompt ceiling and
still large enough to hold an entire long naysayer message. Overridable
per invocation via ``--body-cap``.
"""


def _build_composer(
    backend: str,
    identity: str,
    *,
    claude_cli: str = DEFAULT_CLAUDE_CLI,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    cwd: str | None = None,
    model: str | None = DEFAULT_MODEL,
    prompt_version: str = DEFAULT_PROMPT_VERSION,
) -> DecisionRequestComposer:
    """Resolve a backend name into a port implementation.

    S1 ships ``stub`` and its three failure variants (``fail-timeout`` /
    ``fail-empty`` / ``fail-error``) — the failure variants are what
    A-2 exercises. S3 adds ``claude-code``, which shells out to the
    Claude Code CLI under the D-35..D-43 constraints spelled out in
    ``spec/slices/S3-claude-code-composer.md``.
    """
    if backend == "stub":
        return StubComposer(identity_name=identity)
    if backend == "fail-timeout":
        return FailingStubComposer(kind="timeout", identity_name=identity)
    if backend == "fail-empty":
        return FailingStubComposer(kind="empty", identity_name=identity)
    if backend == "fail-error":
        return FailingStubComposer(kind="error", identity_name=identity)
    if backend == "claude-code":
        return ClaudeCodeComposer(
            identity_name=identity,
            cli_path=claude_cli,
            timeout_seconds=timeout_seconds,
            cwd=cwd,
            model=model,
            prompt_version=prompt_version,
        )
    # NB: an unknown backend is a usage error, not a composer failure —
    # exit non-zero (see module docstring).
    raise SystemExit(
        f"unknown backend: {backend!r} "
        "(choose stub / fail-timeout / fail-empty / fail-error / claude-code)"
    )


def _parse_input(raw: str) -> DecisionRequestInput:
    """Parse the stdin JSON payload into a :class:`DecisionRequestInput`.

    Usage errors (invalid JSON, wrong schema_version, missing required
    field) raise :class:`SystemExit` — see module docstring for why they
    are treated differently from composer failures.
    """
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid input JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SystemExit(f"input must be a JSON object, got {type(payload).__name__}")
    version = payload.get("schema_version")
    if version != INPUT_SCHEMA_VERSION:
        raise SystemExit(
            f"unsupported input schema_version={version!r}; this CLI accepts "
            f"schema_version={INPUT_SCHEMA_VERSION}"
        )
    tail_raw = payload.get("tail", [])
    if not isinstance(tail_raw, list):
        raise SystemExit(f"tail must be a list, got {type(tail_raw).__name__}")
    tail: list[ThreadTailMessage] = []
    for i, item in enumerate(tail_raw):
        if not isinstance(item, dict):
            raise SystemExit(f"tail[{i}] must be an object, got {type(item).__name__}")
        try:
            tail.append(
                ThreadTailMessage(
                    msg_id=str(item["msg_id"]),
                    author=str(item["author"]),
                    body=str(item["body"]),
                )
            )
        except KeyError as exc:
            raise SystemExit(f"tail[{i}] is missing required field {exc.args[0]!r}") from exc
    try:
        return DecisionRequestInput(
            project=str(payload["project"]),
            thread_id=str(payload["thread_id"]),
            last_msg_id=str(payload["last_msg_id"]),
            stop_reason=str(payload["stop_reason"]),
            rounds=int(payload["rounds"]),
            thread_title=str(payload.get("thread_title", "")),
            tail=tuple(tail),
            tail_requested=int(payload["tail_requested"]),
            total_messages=int(payload["total_messages"]),
        )
    except KeyError as exc:
        raise SystemExit(f"input missing required field {exc.args[0]!r}") from exc
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"input rejected: {exc}") from exc


def _now_iso() -> str:
    """Compose-time timestamp, ISO 8601 UTC.

    Extracted so tests can monkey-patch it if they ever need to freeze
    the clock. Not exported.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_extras(composer: DecisionRequestComposer) -> dict[str, str]:
    """Pull ``last_extras`` off a composer instance, tolerating its absence.

    S3 spec "Extras carrier": rather than adding an ``extras`` field to
    :class:`DecisionRequestOutput` (which would change a value-object
    shape S3 committed not to touch), backends signal per-call telemetry
    by writing to a mutable :attr:`last_extras` attribute. This helper
    reads it defensively so :class:`StubComposer` and other backends that
    don't set it keep working.

    Only string→string entries survive; a backend that shoves an int in
    gets it coerced (``str(...)``), matching the envelope's declared
    shape ``dict[str, str]``.
    """
    raw = getattr(composer, "last_extras", None) or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _refer_back_extras(rb: ReferBack) -> dict[str, str]:
    out = {
        "composer_route": "refer_back",
        "refer_back_kind": rb.kind.value,
        "refer_back_reason": rb.reason,
        "refer_back_tier_c_substituted": "true" if rb.tier_c_substituted else "false",
    }
    if rb.goal_msg_id:
        out["refer_back_goal"] = rb.goal_msg_id
    return out


def _apply_tier_c_substitution(
    envelope: DecisionRequestEnvelope, head_body: str | None
) -> DecisionRequestEnvelope:
    """Turn a ``means_only`` refer-back into ``needs_supplement`` on a Tier-C head.

    Design rev.2 §2: a Tier-C question is never one the agents may settle themselves, so
    no refer-back on a Tier-C head says "choose the means yourselves". The rule itself is
    :func:`.v4_answer.substitute_for_tier_c`; this applies it to the envelope and rebuilds
    the ``error`` text from the kind in force. ``head_body`` must be the head's FULL body:
    the head is judged with the conductor's own reader
    (:func:`spirrow_mindwire.conductor.handoff.declares_tier_c`), and when the full body
    is not known (``None``) the head cannot be cleared, so it is treated as Tier-C — the
    safe side. Pinned by ``tests/test_v4_composer.py::TestTierCSubstitution``.
    """
    if envelope.composer_status is not ComposerStatus.REFERRED:
        return envelope
    if envelope.extras.get("refer_back_kind") != ReferBackKind.MEANS_ONLY.value:
        return envelope
    from spirrow_mindwire.conductor.handoff import declares_tier_c

    if head_body is not None and not declares_tier_c(head_body):
        return envelope
    rb = substitute_for_tier_c(
        ReferBack(
            kind=ReferBackKind.MEANS_ONLY,
            reason=envelope.extras.get("refer_back_reason", ""),
            goal_msg_id=envelope.extras.get("refer_back_goal") or None,
        )
    )
    extras = {k: v for k, v in envelope.extras.items() if k not in REFER_BACK_EXTRAS_KEYS}
    extras.update(_refer_back_extras(rb))
    return dataclasses.replace(envelope, extras=extras, error=refer_back_diagnostic(rb.kind))


def _usable_deadline_seconds(seconds: float) -> bool:
    """Finite, positive, and representable as a :class:`timedelta` (Obj-1-9)."""
    if not math.isfinite(seconds) or seconds <= 0:
        return False
    try:
        timedelta(seconds=seconds)
    except OverflowError:
        return False
    return True


def _no_referral_eligibility(envelope: DecisionRequestEnvelope) -> ComposeFailedDetail | None:
    """The CLI has no eligibility source yet, and main() refuses ``--progress-dir`` with
    prompt v4, so a refer-back never reaches the runner from here. Should one arrive, it
    is refused, never recorded as ``done``."""
    raise RuntimeError("refer-back reached the attempt runner with no eligibility verdict")


def compose_once(
    composer: DecisionRequestComposer,
    request: DecisionRequestInput,
) -> DecisionRequestEnvelope:
    """Invoke the composer once and package the outcome into an envelope.

    Extracted from :func:`main` so both the CLI and any in-process test
    caller go through the exact same envelope-shaping rules. If this
    function raises, that is a bug in the value objects (the failure
    branches all produce a well-formed envelope by construction).
    """
    signature = f"{request.stop_reason}:{request.last_msg_id}"
    common: dict[str, object] = {
        "project": request.project,
        "thread_id": request.thread_id,
        "signature": signature,
        "composed_at": _now_iso(),
        "identity_used": composer.identity_name,
        "last_msg_id": request.last_msg_id,
        "stop_reason": request.stop_reason,
        "rounds": request.rounds,
        "tail_requested": request.tail_requested,
        "omitted_count": request.omitted_count,
    }
    try:
        output = composer.compose(request)
    except DecisionComposerReferredBackError as exc:
        # Caught before DecisionComposerError, its base: a valid refer-back is not a failure.
        extras = _extract_extras(composer)
        extras.update(_refer_back_extras(exc.refer_back))
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.REFERRED,
            output=None,
            error=str(exc),
            extras=extras,
        )
    except DecisionComposerTimeoutError as exc:
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.TIMEOUT,
            output=None,
            error=str(exc) or "composer timed out",
            extras=_extract_extras(composer),
        )
    except DecisionComposerEmptyError as exc:
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.EMPTY,
            output=None,
            error=str(exc) or "composer returned empty",
            extras=_extract_extras(composer),
        )
    except DecisionComposerError as exc:
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.ERROR,
            output=None,
            error=str(exc) or "composer failed",
            extras=_extract_extras(composer),
        )
    except Exception as exc:  # I-2: never let a bare raise escape.
        # A backend that raised something outside DecisionComposerError is
        # a bug in the backend, not a bug in the composer contract. Report
        # it in the envelope so the wrapper still fires the raw ping and
        # the failure is visible in the digest.
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.ERROR,
            output=None,
            error=f"composer raised {type(exc).__name__}: {exc}",
            extras=_extract_extras(composer),
        )
    # Success path.
    if output.tail_used > len(request.tail):
        return DecisionRequestEnvelope(
            **common,  # type: ignore[arg-type]
            tail_used=0,
            composer_status=ComposerStatus.ERROR,
            output=None,
            error=(
                f"composer claimed tail_used={output.tail_used} but was given "
                f"{len(request.tail)} messages; refusing to record the lie"
            ),
            extras=_extract_extras(composer),
        )
    return DecisionRequestEnvelope(
        **common,  # type: ignore[arg-type]
        tail_used=output.tail_used,
        composer_status=ComposerStatus.OK,
        output=output,
        error=None,
        extras=_extract_extras(composer),
    )


# --------------------------------------------------------------------------- #
# Tail fetching (D-38)
# --------------------------------------------------------------------------- #

#: What a :data:`TailFetcher` returns:
#: ``(tail_messages, total_messages, total_chars_after_cap, any_body_truncated, head_body_raw)``.
TailFetchResult = tuple[tuple[ThreadTailMessage, ...], int, int, bool, str | None]

# ``TailFetcher`` is the seam tests inject to avoid hitting the network. In
# production it is :func:`_default_fetch_tail`, which delegates to the same
# magickit MCP tool ``scripts/parked_humans.py`` uses.
#
# Contract of the fifth element, ``head_body_raw`` (T-decision-material-parked-lane-push,
# Bohr msg-6236 §2, Einstein msg-6237 advisory):
#
#   ``head_body_raw`` MUST be the body of the LAST message in ``tail_messages`` (the head the
#   composer read, whose id becomes ``extras.head_msg_id_read``) exactly as the chatroom returned
#   it — BEFORE ``body_cap`` truncation. It MUST NOT be ``tail_messages[-1].body``: that body is
#   capped, and the cap cuts off the END of the message, which is exactly where the
#   ``mindwire:stop`` marker (just above ``NEXT: human``) and the ``OPERATOR-TASK:`` /
#   ``TIER-C-CHECK:`` / ``NEXT: operator`` lines live. ``classify_parked`` reads those; a capped
#   body silently files a long ``NEXT: operator`` head as a decision (the P-2 bug). ``None`` when
#   ``tail_messages`` is empty. Every fetcher — production and test fakes — must honour this.
#   The fetcher only transports the raw body; it does not classify it.
TailFetcher = Callable[
    [str, str, int, int],  # project, thread_id, count, body_cap
    Awaitable[TailFetchResult],
]


async def _default_fetch_tail(
    project: str,
    thread_id: str,
    count: int,
    body_cap: int,
) -> TailFetchResult:
    """Fetch the last ``count`` messages of ``thread_id`` via magickit MCP.

    Reuses the exact tool ``scripts/parked_humans.py`` uses
    (``chatroom_get_thread`` in ``mode="full"``) so a thread that looks
    parked to S4 looks identically shaped to S3's tail fetch — no
    divergence in "what is the thread" between the two probes.

    Bodies exceeding ``body_cap`` are truncated with a trailing ``… (省略)``
    marker; the caller records whether any body was truncated in the
    envelope's extras (``tail_truncated``). The fifth element is the head's
    body *before* that cap (see the :data:`TailFetcher` contract).
    """
    # Lazy import: keeps the CLI importable in environments that lack the
    # magickit dependency (unit-test-only harness, dry-run tooling).
    from spirrow_mindwire.magickit.client import StreamableHttpChatroomMcp

    mcp = StreamableHttpChatroomMcp(None)
    fetched: object = await mcp.call_tool(
        "chatroom_get_thread",
        {"project": project, "thread_id": thread_id, "mode": "full"},
    )
    if not isinstance(fetched, dict):
        raise DecisionComposerError(
            f"chatroom_get_thread returned non-dict: type={type(fetched).__name__}"
        )
    messages_raw = fetched.get("messages")
    if not isinstance(messages_raw, list):
        raise DecisionComposerError("chatroom_get_thread returned no messages list")
    total_messages = len(messages_raw)

    tail_slice = messages_raw[-count:] if count > 0 else []
    out: list[ThreadTailMessage] = []
    total_chars = 0
    any_truncated = False
    head_body_raw: str | None = None
    for m in tail_slice:
        if not isinstance(m, dict):
            continue
        body = str(m.get("content") or "")
        # The body of the message appended LAST (non-dict items are skipped above, so this is
        # not ``tail_slice[-1]``), taken before the cap — the :data:`TailFetcher` contract.
        head_body_raw = body
        if len(body) > body_cap:
            body = body[:body_cap] + "… (省略)"
            any_truncated = True
        total_chars += len(body)
        out.append(
            ThreadTailMessage(
                msg_id=str(m.get("msg_id") or ""),
                author=str(m.get("author") or ""),
                body=body,
            )
        )
    return tuple(out), total_messages, total_chars, any_truncated, head_body_raw


def _apply_fetched_tail(
    request: DecisionRequestInput,
    tail: tuple[ThreadTailMessage, ...],
    total_messages: int,
    tail_requested: int,
) -> DecisionRequestInput:
    """Return a new input with the fetched tail folded in.

    Uses :func:`dataclasses.replace` so any future field additions to
    :class:`DecisionRequestInput` do not need to be mirrored here.
    ``tail_requested`` is set to the CLI-side ``--tail N`` bound (which
    may exceed the actual fetched count when the thread is short), so
    ``omitted_count`` reports honestly.
    """
    return dataclasses.replace(
        request,
        tail=tail,
        tail_requested=tail_requested,
        total_messages=max(total_messages, len(tail)),
    )


def _run_tail_fetch(
    fetcher: TailFetcher,
    project: str,
    thread_id: str,
    count: int,
    body_cap: int,
) -> TailFetchResult:
    """Run an async :type:`TailFetcher` and return its result synchronously.

    Extracted so tests can pass a coroutine-returning fake without having
    to think about the asyncio boundary. Production path calls
    :func:`_default_fetch_tail`, which is what
    :data:`DEFAULT_TAIL_FETCHER` binds.
    """
    import asyncio

    async def _run() -> TailFetchResult:
        # Wrap the caller-supplied awaitable in a coroutine so ``asyncio.run``
        # (which requires a coroutine, not any awaitable) accepts it. Awaiting
        # a coroutine object returned by an ``async def`` fake works too.
        return await fetcher(project, thread_id, count, body_cap)

    return asyncio.run(_run())


#: The envelope extras keys carrying the parked-lane classification of the head the composer read.
_PARKED_LANE_KEYS: tuple[str, ...] = ("parked_lane", "operator_task", "protocol_violation")


def _parked_lane_extras(head_body: str) -> dict[str, str]:
    """Classify ``head_body`` (pre-cap) into the envelope's parked-lane extras.

    ``extras`` is ``dict[str, str]``, so ``protocol_violation`` travels as the string ``"true"`` /
    ``"false"`` (the ``tail_truncated`` precedent); the wrapper maps it to a JSON bool explicitly
    (``Get-ParkedLaneFields`` in ``deploy/run-conductor-scheduled.ps1``). ``operator_task`` is
    present only when the classification carries one.
    """
    from spirrow_mindwire.conductor.parked_lane import classify_parked

    result = classify_parked(head_body)
    out: dict[str, str] = {
        "parked_lane": result.lane.value,
        "protocol_violation": "true" if result.protocol_violation else "false",
    }
    if result.operator_task:
        out["operator_task"] = result.operator_task
    return out


#: The envelope extras keys carrying the conductor human stop of the head the composer read
#: (:mod:`spirrow_mindwire.conductor.human_stop`; magickit "判例による一次対応" §C). Only
#: :func:`main` writes them, like the parked-lane keys.
_HUMAN_STOP_KEYS: tuple[str, ...] = ("human_stop", "human_stop_pr_ref")


def _is_human_stop_key(key: str) -> bool:
    """True for a reserved human-stop key in any letter case (see the merge in :func:`main`)."""
    return key.casefold() in _HUMAN_STOP_KEYS


def _human_stop_extras(head_author: str, head_body: str) -> dict[str, str]:
    """Classify the head the composer read into the envelope's human-stop extras.

    Empty for every head that is neither an R6 note nor a guard (i) redirect, so those envelopes
    carry no key (the receiver then has NULL, which is how every head was sent before).
    ``human_stop_pr_ref`` is present only for ``already_reviewed``. The wrapper maps the keys to
    the material PUT's ``human_stop`` / ``human_stop_pr_ref`` (``Get-HumanStopFields`` in
    ``deploy/run-conductor-scheduled.ps1``).
    """
    from spirrow_mindwire.conductor.human_stop import classify_human_stop

    result = classify_human_stop(head_author, head_body)
    if result.kind is None:
        return {}
    out: dict[str, str] = {"human_stop": result.kind.value}
    if result.pr_ref:
        out["human_stop_pr_ref"] = result.pr_ref
    return out


#: The envelope extras keys carrying the v2 Tier-C rule file hash (T-material-put-sends-rules-hash,
#: Bohr msg-9992 §1-§2 / msg-9994, Einstein msg-9993 / approved). Only :func:`main` writes them:
#: a same-named key from the composer is dropped, then the CLI's own values are put in.
#: ``rules_json`` / ``rules_list_error`` carry the rule list built from the same load
#: (T-material-put-sends-rules-list, Bohr msg-11053 §2 / msg-11055 rev.2, Einstein go on rev.2).
_RULES_HASH_KEYS: tuple[str, ...] = (
    "rules_hash",
    "rules_hash_error",
    "rules_snapshot",
    "rules_json",
    "rules_list_error",
    "rules_commit",
    "rules_origin",
)


def _load_rules_settings() -> MindwireSettings:
    """The settings the rules hash is resolved from. A seam so tests can inject a failure."""
    from spirrow_mindwire.config import load_settings

    return load_settings()


def _rules_hash_extras(head: tuple[str, str, str] | None = None) -> dict[str, str]:
    """The six articles' version for the material PUT: ``rules_hash`` (+ ``rules_commit``,
    ``rules_origin``, ``rules_snapshot``, ``rules_json``).

    T-tierc-rules-source-in-spirrow-docs (Bohr msg-11809 Obj-1-2): the canonical text is
    spirrow-docs ``main``, and the PUT must carry the version Jev **judged** with, not whatever
    ``main`` says by the time the PUT goes out. So:

    * **judged** — the Tier-C annotation for ``head`` = ``(project, thread_id, msg_id)`` — the
      same key the wrapper's Jev lookup uses (``head_msg_id_read``) — names the
      version (``rules_commit`` / ``rules_sha256``, written by the Conductor at judgement time).
      That version is sent as is; its text comes from the snapshot ``<snapshot_dir>/<sha>.toml``
      and is checked against the sha. Nothing is fetched. A missing / mismatching snapshot still
      sends the hash and commit, with ``rules_list_error`` instead of ``rules_json``.
      An annotation that records ``rules_sha256`` but no ``rules_commit`` sends the hash (and
      the snapshot-checked list) without a commit.
    * **no version** — an annotation for ``head`` that records no ``rules_sha256`` (written
      before the field existed), or an annotation store that cannot be read: a judgement exists
      or may exist, so the current rules are **not** sent in its place; the result is
      ``rules_hash_error`` only (#694 PR-gate round 1 Obj-1).
    * **fetched** — confirmed absence (no annotation file, or no annotation for this head; or
      ``head`` unknown): there is no judgement to match, so the current version is read Magickit
      → clone ``origin/main``. This CLI **never fetches** the clone (``allow_fetch=False``); only
      the Conductor does. A malformed annotation line is skipped by the reader and counts as
      absence.
    pin: ``tests/test_decision_request.py::TestCliRulesOrigin``.

    The local ``<data_dir>/config/tierc_rules.toml`` is never read.

    Returns either the keys above or ``{"rules_hash_error": "<ExcType>: <msg>"}`` with no
    ``rules_hash`` (D-34 fail-open: the PUT still goes out). Never raises (I-2).
    """
    try:
        from spirrow_mindwire.config import (
            resolve_tierc_annotations_path,
            resolve_tierc_docs_clone,
            resolve_tierc_rules_snapshot_dir,
        )
        from spirrow_mindwire.decider.annotation import read_annotations
        from spirrow_mindwire.decider.questions import TierCRulesError, parse_tierc_rules
        from spirrow_mindwire.decider.rules_source import TierCRulesSource, magickit_mcp_fetcher

        settings = _load_rules_settings()
        judged = None
        if head is not None:
            try:
                anns, _skipped = read_annotations(resolve_tierc_annotations_path(settings))
            except OSError as exc:
                # Whether Jev judged this head cannot be told: current rules would risk pairing
                # an existing judgement with other articles (#694 PR-gate round 1 Obj-1).
                return {
                    "rules_hash_error": (
                        f"annotation store unreadable, judged version unknown: "
                        f"{type(exc).__name__}: {exc}"
                    )
                }
            ann = anns.get(head)
            if ann is not None:
                if not ann.rules_sha256:
                    # A judgement exists but names no version (written before the field
                    # existed): the current rules are not sent in its place.
                    return {
                        "rules_hash_error": (
                            "judgement for this head records no rules version; "
                            "current rules withheld"
                        )
                    }
                judged = ann
        if judged is not None:
            assert judged.rules_sha256 is not None
            out = {"rules_hash": judged.rules_sha256, "rules_origin": "judged"}
            if judged.rules_commit:
                out["rules_commit"] = judged.rules_commit
            snap = resolve_tierc_rules_snapshot_dir(settings) / f"{judged.rules_sha256}.toml"
            try:
                rules = parse_tierc_rules(snap.read_bytes(), source=str(snap))
            except (OSError, TierCRulesError) as exc:
                out["rules_snapshot"] = "missing"
                out["rules_list_error"] = f"snapshot unreadable: {type(exc).__name__}: {exc}"
                return out
            if rules.sha256 != judged.rules_sha256:
                out["rules_snapshot"] = "mismatch"
                out["rules_list_error"] = f"snapshot {snap.name} hashes to {rules.sha256}"
                return out
            out["rules_snapshot"] = "present"
            _add_rules_list(out, rules)
            return out
        source = TierCRulesSource(
            clone=resolve_tierc_docs_clone(settings),
            docs_path=settings.decider.tierc.source.docs_path,
            magickit=magickit_mcp_fetcher(),
            allow_fetch=False,
        )
        loaded = source.load()
    except Exception as exc:
        return {"rules_hash_error": f"{type(exc).__name__}: {exc}"}
    rules = loaded.rules
    out = {"rules_hash": rules.sha256, "rules_commit": loaded.commit, "rules_origin": "fetched"}
    # Everything snapshot-related, including resolving the snapshot directory, sits in this
    # snapshot-only try: a failure here must not withhold the hash already computed above.
    try:
        from spirrow_mindwire.adapters.decider_lexora import snapshot_tierc_rules

        snapshot_dir = resolve_tierc_rules_snapshot_dir(settings)
        saved = snapshot_tierc_rules(rules, snapshot_dir)
    except Exception:  # snapshot_tierc_rules never raises; resolver/import failures still must not.
        saved = False
    out["rules_snapshot"] = "saved" if saved else "failed"
    _add_rules_list(out, rules)
    return out


def _add_rules_list(out: dict[str, str], rules: TierCRules) -> None:
    """``rules_json`` or ``rules_list_error`` from the SAME ``rules`` the hash came from (no
    re-read). Its own try: a failure withholds only the list, never the hash (Bohr msg-11053 §2,
    D-34 fail-open)."""
    try:
        from spirrow_mindwire.decider.questions import (
            build_rules_catalog,
            validate_rules_catalog,
        )

        catalog = build_rules_catalog(rules)
        problem = validate_rules_catalog(catalog)
        if problem is None:
            out["rules_json"] = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        else:
            out["rules_list_error"] = problem
    except Exception as exc:
        out["rules_list_error"] = f"{type(exc).__name__}: {exc}"


#: The envelope extras keys carrying the spawnability map
#: (T-decision-material-carries-spawn-blocked, Bohr msg-11446 §2 / msg-11448, Einstein go).
#: Only :func:`main` writes them, like :data:`_RULES_HASH_KEYS`: a same-named key from the
#: composer is dropped.
_SPAWN_BLOCKED_KEYS: tuple[str, ...] = ("spawn_blocked_json", "spawn_blocked_error")


def _load_spawn_settings() -> MindwireSettings:
    """The settings the embodiment table is read from. A seam so tests can inject a failure."""
    from spirrow_mindwire.config import load_settings

    return load_settings()


def _spawn_blocked_extras() -> dict[str, str]:
    """The identities the Conductor will not spawn, for the material PUT's ``spawn_blocked``.

    Built the way the Conductor builds its table: ``[conductor.identity_embodiment]`` through
    :func:`normalize_embodiment_table` (``loop_runner`` -> ``Conductor.__init__``), then
    :func:`blocked_identities`, which applies the Conductor's own :func:`blocked_embodiment`.
    Keys are ADR-11 partition keys; nothing here is hard-coded.

    Returns exactly one of:

    * ``{"spawn_blocked_json": <compact JSON object>}`` — ``"{}"`` included, which means "nobody is
      blocked" on the receiver;
    * ``{"spawn_blocked_error": "<ExcType>: <msg>"}`` — settings load or table normalisation failed.
      No ``spawn_blocked_json`` key, so the wrapper leaves the field out and the receiver reads
      "not determined". ``{}`` is never sent in its place.

    Never raises: the envelope must come back on stdout whatever happens here (I-2).
    """
    try:
        from spirrow_mindwire.identity.embodiment import (
            blocked_identities,
            normalize_embodiment_table,
        )

        settings = _load_spawn_settings()
        table = normalize_embodiment_table(dict(settings.conductor.identity_embodiment))
        blocked = blocked_identities(table)
        return {
            "spawn_blocked_json": json.dumps(
                blocked, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
        }
    except Exception as exc:
        return {"spawn_blocked_error": f"{type(exc).__name__}: {exc}"}


# Module-level default: swappable in tests by monkey-patching this attribute
# on the :mod:`.cli` module (kept separate from a --flag so tests do not
# need to route a fetcher through argparse).
DEFAULT_TAIL_FETCHER: TailFetcher = _default_fetch_tail


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Returns 0 on a successfully composed envelope AND on a caught
    composer failure (both write a JSON envelope to stdout). Returns
    non-zero only on a usage error — the sweep's caller side treats
    that as "the pipe is broken", the same category as "config file
    missing".
    """
    parser = argparse.ArgumentParser(
        prog="mindwire-compose-decision",
        description="Compose a structured decision request for a parked thread.",
    )
    parser.add_argument(
        "--backend",
        default="stub",
        help=(
            "Composer backend to use. S1 ships 'stub' plus the failure "
            "variants 'fail-timeout' / 'fail-empty' / 'fail-error' for A-2 "
            "regression coverage. S3 adds 'claude-code' (D-35 headless "
            "subprocess, tool-less, neutral cwd)."
        ),
    )
    parser.add_argument(
        "--identity",
        default=DEFAULT_STUB_IDENTITY,
        help=(
            "Persona label to record in the envelope's identity_used field "
            "(I-5). Must not be one of the design-roster role personas."
        ),
    )
    parser.add_argument(
        "--input",
        default="-",
        help="Path to the input JSON payload; '-' reads stdin (default).",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=0,
        help=(
            "D-38: fetch this many tail messages via chatroom_get_thread before "
            "invoking the composer, overriding the 'tail' array in the input "
            "JSON. 0 (default) preserves the S2 stub/test path where the payload "
            "carries its own tail. The wrapper (deploy/run-conductor-scheduled.ps1) "
            "passes $DecisionComposerTailLimit here for --backend claude-code."
        ),
    )
    parser.add_argument(
        "--body-cap",
        type=int,
        default=DEFAULT_TAIL_BODY_CAP,
        help=(
            "D-38: per-body character cap applied to each tail message BEFORE "
            "assembly. Cap fires before any count reduction so F-1's "
            "'was N enough?' diagnostic stays honest."
        ),
    )
    parser.add_argument(
        "--claude-cli",
        default=DEFAULT_CLAUDE_CLI,
        help=(
            "Override the 'claude' executable path/name (for tests and pinned "
            "deployments). Ignored unless --backend claude-code."
        ),
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help=(
            "Override the child's working directory (D-37: default is a system "
            "temp dir OUTSIDE the repo so the child cannot find CLAUDE.md or "
            "persona settings)."
        ),
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=(
            "Model the composer child runs on (cost-reduction design §7; default "
            f"{DEFAULT_MODEL!r}). Pass an empty string to send no --model flag and let the "
            "Claude Code CLI pick its own default. Ignored unless --backend claude-code."
        ),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "Wall-clock ceiling for the child (D-35). Matches the wrapper's "
            "$DecisionComposerTimeoutSeconds; kept as a knob for tests."
        ),
    )
    parser.add_argument(
        "--prompt-version",
        default=DEFAULT_PROMPT_VERSION,
        choices=("3", "4"),
        help=(
            "Composer prompt version (default %(default)s). '4' turns on the question-etiquette "
            "path (refer-back, required recommendation); it stays off until the recovery path "
            "and the board contract are deployed. Ignored unless --backend claude-code."
        ),
    )
    parser.add_argument(
        "--progress-dir",
        default=None,
        help=(
            "Directory of per-request compose-progress records (thread "
            "T-decision-composer-prompt-v4-question-etiquette, rev.7 §0). When given, this call "
            "runs at most one of the request's three composer attempts, each with its own "
            "deadline. Not given: one plain composer call, as before."
        ),
    )
    parser.add_argument(
        "--attempt-deadline-seconds",
        type=float,
        default=DEFAULT_ATTEMPT_DEADLINE.total_seconds(),
        help=(
            "Per-attempt deadline with --progress-dir (default %(default)s s: the 15-minute "
            "start value of rev.7 §0, used until run times are measured). The composer's "
            "--timeout-seconds is capped at it."
        ),
    )
    args = parser.parse_args(argv)
    if args.progress_dir:
        # PR #720 gate round 1, Obj-1-9: a deadline that is not a finite, positive,
        # representable duration is a usage error, before any composer or progress file.
        # Pinned by tests/test_attempt_runner.py::test_cli_rejects_invalid_deadline.
        if not _usable_deadline_seconds(args.attempt_deadline_seconds):
            parser.error(
                "--attempt-deadline-seconds must be a finite positive number of seconds "
                f"(got {args.attempt_deadline_seconds!r})"
            )
        # PR #720 gate round 1, Obj-1-3 (cut): a v4 refer-back may only end an attempt as
        # ``done`` once its posting eligibility is known, and that verdict has no source
        # until the wrapper wiring lands. Pinned by
        # tests/test_attempt_runner.py::test_cli_refuses_v4_with_progress_dir.
        if args.prompt_version != "3":
            parser.error(
                "--progress-dir cannot be combined with --prompt-version 4 yet: no "
                "refer-back eligibility verdict is wired"
            )

    if args.input == "-":
        raw = sys.stdin.read()
    else:
        with open(args.input, encoding="utf-8") as f:
            raw = f.read()

    request = _parse_input(raw)

    # D-38 tail fetch — Python side pulls the tail so the child never
    # touches the chatroom (D-36). Runs BEFORE composer construction so
    # the composer receives an already-populated request.
    fetch_extras: dict[str, str] = {}
    # Parked-lane keys (_PARKED_LANE_KEYS): written AFTER the composer-extras merge below so the
    # tail fetch is their only source (Bohr msg-6236 §4).
    parked_extras: dict[str, str] = {}
    human_stop_extras: dict[str, str] = {}
    # The full body of the head the composer read, for the v4 Tier-C substitution.
    head_body_for_tier_c: str | None = None
    if args.tail > 0:
        try:
            (
                fetched_tail,
                total_messages,
                total_chars,
                any_truncated,
                head_body_raw,
            ) = _run_tail_fetch(
                DEFAULT_TAIL_FETCHER,
                request.project,
                request.thread_id,
                args.tail,
                args.body_cap,
            )
        except Exception as exc:  # I-2: a tail-fetch failure must not sink the
            # notification path. We fall back to the payload tail (which may be
            # empty), record the failure in extras, and let the composer proceed —
            # the composer will produce a legitimate "EMPTY" (no useful tail) or
            # an on-the-header question, both of which are visible degradation.
            fetch_extras["tail_fetch_error"] = f"{type(exc).__name__}: {exc}"
        else:
            request = _apply_fetched_tail(
                request,
                fetched_tail,
                total_messages=total_messages,
                tail_requested=args.tail,
            )
            fetch_extras["tail_count"] = str(len(fetched_tail))
            fetch_extras["tail_chars"] = str(total_chars)
            fetch_extras["tail_truncated"] = "true" if any_truncated else "false"
            # I-16 (T-decision-material-push msg-1445 §DM-4): record the head
            # message id the composer *actually read* — chatroom_get_thread in
            # mode="full" returns messages in msg_id-ascending order, so the
            # tail's last element is the thread head at the moment of the
            # fetch. The wrapper's material push reads this key ONLY (never
            # falls back to ``last_msg_id``, which is the conductor stop line,
            # not what the composer read; using it would let the composer
            # claim a head it never observed, and the receiving side cannot
            # detect the lie).
            #
            # A defensive empty-list check keeps a well-behaved fetcher that
            # somehow returned an empty tuple without raising (unlikely but
            # possible) from crashing the composer with IndexError — DM-4's
            # rule is "if the composer did not read a head, do not send one",
            # not "crash and take the notification path down with us"
            # (Einstein msg-1446 §1).
            if fetched_tail:
                fetch_extras["head_msg_id_read"] = fetched_tail[-1].msg_id
                # T-decision-material-parked-lane-push (magickit msg-1070 §2.1, Bohr msg-6236
                # §2): classify the SAME head whose id was just recorded, in the same branch, so
                # the lane on the material and ``head_msg_id_read`` cannot describe two different
                # messages. Classified on the pre-cap body: the markers sit at the end. A fetcher
                # that returns no raw body falls back to the (possibly capped) tail body.
                # The Tier-C substitution takes the FULL body only: a capped body can hide a
                # trailing TIER-C marker, so without the raw body the head stays unknown
                # (None = treated as Tier-C; PR #720 gate round 1, Obj-1-4).
                head_body_for_tier_c = head_body_raw
                parked_extras = _parked_lane_extras(
                    head_body_raw if head_body_raw is not None else fetched_tail[-1].body
                )
                # The human stop of the same head (magickit "判例による一次対応" §C), from the
                # same pre-cap body and the head's author.
                human_stop_extras = _human_stop_extras(
                    fetched_tail[-1].author,
                    head_body_raw if head_body_raw is not None else fetched_tail[-1].body,
                )

    composer = _build_composer(
        args.backend,
        args.identity,
        claude_cli=args.claude_cli,
        timeout_seconds=(
            min(args.timeout_seconds, args.attempt_deadline_seconds)
            if args.progress_dir
            else args.timeout_seconds
        ),
        cwd=args.cwd,
        model=(args.model if args.model != "" else None),
        prompt_version=args.prompt_version,
    )
    if args.progress_dir:
        envelope = compose_attempt(
            composer,
            request,
            progress_dir=Path(args.progress_dir),
            run_once=compose_once,
            deadline=timedelta(seconds=args.attempt_deadline_seconds),
            referral_eligibility=_no_referral_eligibility,
        )
    else:
        envelope = compose_once(composer, request)
    envelope = _apply_tier_c_substitution(envelope, head_body_for_tier_c)
    if fetch_extras:
        # Merge fetch telemetry into whatever the composer recorded. The
        # composer's own extras take precedence when a key collides — an
        # unlikely case since the fetch keys are distinct — because the
        # composer authored the model call and knows better than we do
        # what its extras mean.
        merged = dict(fetch_extras)
        merged.update(envelope.extras)
        envelope = dataclasses.replace(envelope, extras=merged)
    # The parked-lane keys win over the composer: the composer classified nothing, and a
    # same-named key from it must not relabel the head (Bohr msg-6236 §4). When the fetch failed or
    # read no head, a composer key of that name is dropped too — the fetch is the only source, and
    # an absent key is NULL (= decision) on the receiver, the safe side (A1).
    if parked_extras or any(k in envelope.extras for k in _PARKED_LANE_KEYS):
        merged = {k: v for k, v in envelope.extras.items() if k not in _PARKED_LANE_KEYS}
        merged.update(parked_extras)
        envelope = dataclasses.replace(envelope, extras=merged)
    # The human-stop keys (_HUMAN_STOP_KEYS) are this CLI's alone, like the parked-lane keys: a
    # same-named key from the composer is dropped, and with no head read none is sent. The match
    # is case-insensitive: the wrapper reads the envelope with PowerShell property lookup, which
    # ignores case, so a composer ``Human_Stop`` would otherwise reach the PUT as ``human_stop``
    # (PR #684 gate round 1, Obj-1-1). Pinned by tests/test_decision_request.py::
    # TestCliHumanStopExtras::test_mixed_case_composer_keys_are_dropped.
    if human_stop_extras or any(_is_human_stop_key(k) for k in envelope.extras):
        merged = {k: v for k, v in envelope.extras.items() if not _is_human_stop_key(k)}
        merged.update(human_stop_extras)
        envelope = dataclasses.replace(envelope, extras=merged)
    # The rules-hash keys (_RULES_HASH_KEYS) are this CLI's alone, like the parked-lane keys: drop
    # any the composer returned, then put in the values computed here (Obj-1-3, msg-9994).
    head_read = envelope.extras.get("head_msg_id_read") or request.last_msg_id
    rules_extras = _rules_hash_extras((request.project, request.thread_id, str(head_read)))
    merged = {k: v for k, v in envelope.extras.items() if k not in _RULES_HASH_KEYS}
    merged.update(rules_extras)
    envelope = dataclasses.replace(envelope, extras=merged)
    # The spawnability keys (_SPAWN_BLOCKED_KEYS) are this CLI's alone too (Bohr msg-11446 §2).
    spawn_extras = _spawn_blocked_extras()
    merged = {k: v for k, v in envelope.extras.items() if k not in _SPAWN_BLOCKED_KEYS}
    merged.update(spawn_extras)
    envelope = dataclasses.replace(envelope, extras=merged)
    # D-33 (msg-1394 §14.3): stdout JSON is ASCII-only. The wrapper reads this pipe as UTF-8,
    # but on Windows the child's ``sys.stdout`` encoding is inherited from the console code page
    # (cp932 on the deploy host) and there is no exception path when the two disagree — the
    # JSON structure characters happen to be ASCII either way, so ``json.loads`` succeeds and
    # only the Japanese payload is silently mojibake'd. ``ensure_ascii=True`` (the json default)
    # emits ``\uXXXX`` escapes, which are byte-equivalent under any single-byte-ASCII-compatible
    # encoding. This is the structural fix (msg-1394 §14.3); do NOT rely on PYTHONIOENCODING —
    # that closes the hole only for callers who remember to set it.
    json.dump(envelope.to_json(), sys.stdout, ensure_ascii=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
