"""Head-skip nomination-predicate CLI — the sweep's per-tick launch/defer/skip decision.

Called by ``deploy/run-conductor-scheduled.ps1`` in a **two-phase protocol** (Tier B naysayer
round 5, PR #140):

**Phase 1 (``decide`` — default mode):** batch-evaluate every candidate for the tick, apply
:func:`spirrow_mindwire.conductor.head_skip.decide`, emit one JSON verdict per candidate. This
phase refreshes ONLY the observation-side of the state file (``last_observed_*`` and
``head_observed_at``) for candidates whose head body was successfully re-fetched — the launch
baseline (``last_launch_at``, ``launch_attempts``, ``*_at_launch``) is NEVER touched here. The one
exception is an operator release queued by ``request-release`` (below): before evaluating, live
``decide`` applies it to a candidate, which resets ``launches_same_head`` to 0 and clears the
terminal stop in the same state write. :data:`RELEASES_SHIPPED` turns the whole mechanism off
again if it ever has to be: while it is ``False``, ``request-release`` refuses (exit 2, nothing
written) and ``decide`` applies no release.

Rationale: the sweep processes at most one candidate per tick ("thread did work — sweep done").
If ``decide`` batch-committed launch state for every LAUNCH verdict, all-but-the-first-launched
candidate would be "phantom-launched" — their record would say "we launched" while no session
was ever started, and next tick would apply backoff to threads that never actually ran. That
was measured by the naysayer as an exponential-starvation loop for concurrently eligible
threads. Splitting decide from commit removes the coupling.

**Phase 2 (``commit-launch`` mode):** the sweep, after receiving the ``decide`` verdicts and
deciding which ONE thread to launch, calls ``commit-launch --payload <json>`` (feeding back the
``commit_launch_payload`` from the chosen verdict) BEFORE starting the conductor session. This
records the launch baseline for exactly that thread. Any LAUNCH verdicts the sweep did not act
on are left with their launch baseline untouched — they stay eligible on the next tick.

Input to ``decide`` (JSON, from ``--candidates`` or stdin):

    [
      {"thread_id": "T-a", "head_msg_id": "msg-2242", "control_state": "run"},
      {"thread_id": "T-b", "head_msg_id": "msg-1919", "control_state": "run"},
      ...
    ]

Output of ``decide`` (JSON, to stdout):

    {
      "mode": "decide",
      "verdicts": [
        {
          "thread_id": "T-a", "decision": "launch", "reason": "no-prior-record",
          "token": "bohr", "token_raw": "Bohr", "progressed": false,
          "delay_seconds": 0.0, "eligible_at": "2026-08-11T12:00:00+00:00",
          "attempts_before": 0, "attempts_after": 1,
          "head_msg_id": "msg-2242", "head_fetched": true,
          "commit_launch_payload": {
            "thread_id": "T-a", "head_msg_id": "msg-2242",
            "token": "bohr", "token_raw": "Bohr", "attempts_after": 1,
            "control_state": "run", "head_fetched": true
          }
        },
        ...
      ]
    }

Input to ``commit-launch`` (``--payload <json>`` argument): exactly the
``commit_launch_payload`` object from the corresponding decide verdict.

**Phase 3 (``commit-terminal`` mode):** after the conductor session returns, the sweep feeds
back the run's stop reason and the msg id it stopped on. A reason in
:data:`~spirrow_mindwire.conductor.head_skip.TERMINAL_STOP_REASONS` parks the thread until its
head moves (design §6.2); any other reason CLEARS the terminal state, so the call is
unconditional and the wrapper needs no reason table of its own.

Unlike phase 2 this runs AFTER the session, because a terminal outcome only exists once there
is an outcome. A session killed mid-flight therefore records no terminal state and the thread
stays on the ordinary backoff — the safe direction (it retries) rather than a park nobody
asked for.

Input to ``commit-terminal`` (``--payload <json>``):

    {"thread_id": "T-a", "reason": "no_progress_to_human", "head_msg_id": "msg-244"}

A ``claim_refused`` run also passes ``"claim_verdict"`` and, on a duplicate, ``"claim_holders"``
(the stop line's ``<uuid>:<class>,...``); they are kept as the record's
``terminal_claim_refusal`` (see :func:`_claim_refusal_from_payload`).

**Phase 2b (``revert-launch`` mode):** undo ONE commit-launch whose session never started. The
sweep calls it when ``mindwire-loop`` exited with the dirty-clone code (8): the pre-dispatch clone
guard refused the clone, so no role ran and the launch must count neither in the backoff nor in
the T42 ``launches_same_head`` (T-clone-guard-pin-ignored-only-in-mindwire, design v2.1 D-3a,
Bohr msg-6162). ``commit-launch`` prints the record it replaced as ``prior_record`` beside the
committed ``record``; the sweep feeds that output line back VERBATIM as the revert payload
(``{"thread_id", "record", "prior_record", ...}`` — no PowerShell JSON round-trip). The prior
record is restored (or the key removed when it was ``null``) only if the current record is still
exactly ``record``; otherwise the CLI refuses (exit 1) rather than overwrite a change it did not
make.

**Operator release (``request-release`` / ``list-releases``,
T-terminal-stop-clear-keeps-same-head-launch-count, design v3.1 msg-11801):** an operator who has
removed the cause of a terminal park does NOT write ``head_skip.json`` (it has one writer, this
CLI run by the sweep). ``request-release`` only drops a request file:

    {"thread_id": "T-a", "project": "spirrow-mindwire", "expect_head_msg_id": "msg-11076",
     "actor": "Fermi", "reason": "duplicate session-board row closed (msg-11728)"}

into ``<release-dir>/pending/<request_id>.json`` (``<release-dir>`` defaults to
``head_skip-release-requests`` beside the state file). INV-W (Bohr msg-12324 / msg-12326): the
id is made here (:func:`_new_request_id`, 128 random bits) and never taken from the caller, an id
already present in any of the three directories is refused, and the file is published from a
closed temp file with ``os.link`` (:func:`_publish_request`), so no name is ever replaced.
``decide`` applies it -- count to 0,
terminal park cleared -- inside its own single state write, at most ONE request per thread per
write, and records the pre-release record and the time in the record's ``release_journal``
before it writes ``applied/<request_id>.json`` (the audit record) from that journal. A request
whose head no longer matches, or that fails :func:`validate_release_request` (the rule
``request-release`` also applies), or that is not UTF-8 JSON object at all, moves to
``rejected/``; a file that cannot be opened or read stays pending for the next tick, and while
one is in the scan no new release is applied to any thread (INV-R3). Each outcome records the
``request_sha256`` of the bytes it judged; a pending file is removed only by
:func:`_settle_pending`, when its current bytes hash to that value and the one outcome for its id
is complete (INV-R1), and no outcome is written for an id that already has one, except the
journal's own audit rewrite (INV-R2). INV-R1's scope: under INV-W and its random-uniqueness
assumption, and with temp files cleaned up only while offline, no supported operation
republishes a settled or withdrawn name, so the bytes ``_settle_pending`` verified are the bytes
it removes. INV-R2a: an id that a saved journal names and ``rejected/`` also holds is not
reconciled -- no audit written, nothing settled, the journal's thread gets no new release, one
stderr line per tick (:func:`_journal_conflicts`). The sweep does not write such a rejection
itself: intake never judges a pending file whose id a saved journal names (:func:`_journal_ids`;
pinned by ``tests/test_head_skip_release.py::test_r2a_journal_pending_malformed_is_not_rejected``).
A rejection put there by hand is seen at two snapshots only: the one taken before intake (step 1
then writes no audit, decide exits 0, and ``commit-launch`` refuses while the audit is missing;
``::test_r2a_journal_and_rejection_without_audit_keep_everything_and_refuse_launch``) and the one
taken when :func:`_finish_releases` starts (no audit for that id, decide exits 1;
``::test_r2a_rejection_before_finish_writes_no_audit``). A rejection created between a snapshot
and an audit write is not seen, so creating or restoring outcome files by hand is supported only
while the sweep is stopped (gate #705 r2 #2). ``commit-launch`` refuses a thread whose
journal has no matching ``applied`` audit (:func:`_audit_complete`), so no launch runs on an
unaudited release.
``list-releases`` prints all three directories, read-only.

State file: one JSON object keyed by ``thread_id`` (values are Record dicts per
:func:`~spirrow_mindwire.conductor.head_skip.record_to_json`). Written in both live modes;
``--mode report`` prints the verdicts but touches nothing on disk.

Fail-open contract: if a body fetch fails, the candidate falls through with an UNRESOLVED
token; :func:`decide` then LAUNCHes it. The ``commit_launch_payload`` carries
``head_fetched=False`` so ``commit-launch`` knows to preserve the prior observation rather than
poisoning the cache with an empty parse (round-2 anti-poison rule).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.conductor.handoff import posted_at_of
from spirrow_mindwire.conductor.head_skip import (
    CACHED_TOKEN_POSTED_AT,
    REPORT_MODE_VALUE,
    Decision,
    Record,
    Verdict,
    can_reuse_cached_parse,
    commit_launch,
    commit_observation,
    commit_terminal,
    decide,
    operator_release,
    parse_head_token,
    record_from_json,
    record_to_json,
    release_precondition_failure,
    sanitize_release_reason,
    verdict_to_json,
)
from spirrow_mindwire.conductor.session_board import (
    HOLDER_LOCAL_ALIVE,
    HOLDER_LOCAL_DEAD,
    HOLDER_UNKNOWN,
    ClaimVerdict,
)
from spirrow_mindwire.conductor.turn_class import classify_turn, head_is_merge_self
from spirrow_mindwire.magickit.client import MagickitMcpError, StreamableHttpChatroomMcp

# Windows stdout defaults to a legacy codepage (e.g. cp932). The machine-read
# JSON on stdout uses ``ensure_ascii=True`` on every ``json.dumps`` call, so
# stdout is guaranteed ASCII-only — no reconfiguration needed, and any
# reconfiguration to UTF-8 would in fact corrupt the operator's console by
# writing raw UTF-8 bytes into a cp932 read path (PR #210 gate round-2).
#
# stderr is a separate concern: state-file parse errors quote raw path bytes,
# head_skip reasons may contain em dashes, and a wrapped exception message may
# carry native text. Setting ``errors="backslashreplace"`` — WITHOUT
# overriding the encoding — makes ``print(..., file=sys.stderr)`` incapable of
# raising while preserving the console's native readability for anything
# encodable (Japanese path components stay legible in a cp932 console). The
# ``getattr`` guard exists because ``reconfigure`` is a ``TextIOWrapper``
# method; see ``scripts/dogfood_smoke.py`` for the same probe convention.
_reconfigure_err = getattr(sys.stderr, "reconfigure", None)
if _reconfigure_err is not None:
    _reconfigure_err(errors="backslashreplace")


def _thread_status_of(result: dict[str, Any]) -> str:
    """The magickit thread status inside a ``chatroom_get_thread(mode="full")`` response.

    The status is NESTED: ``result["thread"]["status"]``. There is no top-level ``status`` key
    (operator measurement against production magickit, msg-4749: top-level keys are
    ``digest`` / ``messages`` / ``mode`` / ``thread``). ``chatroom_list_threads`` items are shaped
    differently (top-level ``status``), which is why the extraction lives with each caller and
    only the ``is_terminal_status`` judgment is shared.

    Every malformed shape — no ``thread`` key, ``thread`` not a dict, no / empty ``status`` —
    yields ``""``, which Stage 0 treats as unknown and fails open on (Einstein, blocking 1).
    """
    thread_obj = result.get("thread")
    if not isinstance(thread_obj, dict):
        return ""
    return str(thread_obj.get("status") or "")


async def _fetch_head_body(
    mcp: StreamableHttpChatroomMcp, project: str, thread_id: str
) -> tuple[str, str, str, datetime | None] | None:
    """Return ``(head_msg_id, head_body, thread_status, posted_at)``, or ``None`` on error.

    ``posted_at`` is the head's ``timestamp`` (``None`` when unreadable), for the boundary-5
    ``NEXT: none`` cutoff (``handoff.NONE_MALFORMED_AFTER``).

    Errors are swallowed (fail-open at the caller): a probe gap costs one launched candidate,
    never a silent park. ``None`` means "could not fetch"; the caller synthesises an UNRESOLVED
    body and lets :func:`decide` fall open into LAUNCH. ``thread_status`` is ``""`` when the
    response carries none (see :func:`_thread_status_of`).
    """
    try:
        result: Any = await mcp.call_tool(
            "chatroom_get_thread",
            {"project": project, "thread_id": thread_id, "mode": "full"},
        )
    except MagickitMcpError as exc:
        print(
            f"head_skip: chatroom_get_thread failed for {thread_id}: {exc}",
            file=sys.stderr,
        )
        return None
    if not isinstance(result, dict):
        return None
    messages = result.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    last = messages[-1]
    if not isinstance(last, dict):
        return None
    msg_id = str(last.get("msg_id") or "")
    body = str(last.get("content") or "")
    return (msg_id, body, _thread_status_of(result), posted_at_of(last)) if msg_id else None


def _load_state(path: Path) -> dict[str, Record]:
    """Load ``head_skip.json`` into a ``{thread_id: Record}`` map. Missing / corrupt → empty."""
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"head_skip: state file unreadable ({path}: {exc}) — treating as empty",
            file=sys.stderr,
        )
        return {}
    out: dict[str, Record] = {}
    if isinstance(data, dict):
        for thread_id, rec_dict in data.items():
            if isinstance(rec_dict, dict):
                rec = record_from_json(rec_dict)
                if rec is not None:
                    out[str(thread_id)] = rec
    return out


def _save_state(path: Path, state: dict[str, Record]) -> None:
    """Atomically write the state file (temp + os.replace).

    Atomicity matters because the sweep and an operator can both touch the state directory
    concurrently — a partially-written state that a subsequent tick reads back as corrupt would
    trigger a rebuild-from-empty, which for this state means every thread launches once (a
    thundering herd rather than a silent stall — fail-safe direction, but still avoidable).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    serialisable = {tid: record_to_json(rec) for tid, rec in state.items()}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(serialisable, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)


def _build_commit_launch_payload(
    *,
    thread_id: str,
    head_msg_id: str,
    verdict: Verdict,
    control_state: str,
    head_fetched: bool,
    thread_status: str = "",
    merge_self: bool = False,
) -> dict[str, Any]:
    """The self-describing blob the sweep feeds back to ``commit-launch`` for one thread.

    Includes everything ``commit_launch`` needs — token / token_raw / attempts_after /
    control_state / head_fetched — plus the thread_id and head_msg_id used as the state-file
    key. The blob is intentionally self-describing so ``commit-launch`` can be invoked without
    re-fetching or re-deciding: the sweep already knows what to do, this just records it.
    """
    return {
        "thread_id": thread_id,
        "head_msg_id": head_msg_id,
        "token": verdict.token,
        "token_raw": verdict.token_raw,
        "attempts_after": int(verdict.attempts_after),
        "control_state": control_state,
        "head_fetched": bool(head_fetched),
        "thread_status": thread_status,
        "merge_self": bool(merge_self),
    }


async def _decide_all(
    *,
    project: str,
    candidates: list[dict[str, Any]],
    state: dict[str, Record],
    now: datetime,
    mode: str,
    url: str | None,
) -> tuple[dict[str, Record], list[dict[str, Any]]]:
    """Apply the predicate to every candidate; return the new state + a JSON verdict list.

    This is the ``decide`` phase of the two-phase protocol. Launch-baseline state is **NEVER**
    touched here — the sweep applies it separately via :func:`_apply_commit_launch` for the ONE
    thread it actually chooses to start (see the module docstring for the phantom-launch
    scenario this splits closes).

    Observation-side state IS refreshed when the head body was successfully fetched, regardless
    of the verdict — that fetch is a real observation and caching its result lets the next tick
    skip the fetch. A LAUNCH candidate that the sweep never actually starts still benefits from
    the observation refresh (subsequent ticks re-evaluate and cache-hit).

    ``mode == "report"`` gets the exact same verdicts but the returned state is unchanged from
    the input (the caller then does not persist it).
    """
    mcp = StreamableHttpChatroomMcp(url)
    is_live = mode != REPORT_MODE_VALUE
    verdicts: list[dict[str, Any]] = []
    new_state = dict(state)  # copy — report mode must leave the input untouched
    for cand in candidates:
        thread_id = str(cand.get("thread_id") or "")
        if not thread_id:
            continue
        head_msg_id = str(cand.get("head_msg_id") or "")
        control_state = str(cand.get("control_state") or "")
        rec = new_state.get(thread_id)

        # Decide whether we can reuse the cached parse. Two conditions (both required) —
        # ``can_reuse_cached_parse`` bundles them and is the SOLE cache-hit predicate:
        #   1. cache-hit: ``rec.last_observed_head_msg_id == head_msg_id`` (using the
        #      OBSERVATION field, not ``head_msg_id_at_launch``, so a parked or deferring
        #      thread's cache still hits after it was NOT launched — this is the Tier B
        #      naysayer round-1 fix on PR #140);
        #   2. TTL: the observation is not older than ``HEAD_CACHE_TTL`` (the edit-in-place
        #      recovery path).
        head_body: str
        head_fetched: bool
        # ``""`` = unknown → Stage 0 fails open. Set from the fetch, or from the cached
        # observation on a cache hit (otherwise a cache hit would hide a resolved thread).
        thread_status = ""
        # Boundary 5: the head's posting time. A replay of the cached token reads with
        # ``CACHED_TOKEN_POSTED_AT`` (the cutoff was applied when the token was cached); an
        # unfetchable body has no token, so its ``None`` changes nothing.
        posted_at: datetime | None = None
        if can_reuse_cached_parse(rec, head_msg_id, now):
            # Synthesise a body from the cached NORMALISED token. Round-tripping the same
            # normalised token through ``parse_head_token`` reproduces the identical token, so
            # ``decide()`` reaches the same verdict without a network fetch. Type-narrowing:
            # ``can_reuse_cached_parse`` returns False for a None record, so ``rec`` is present
            # in this branch.
            assert rec is not None
            head_body = f"NEXT: {rec.last_observed_nomination}"
            head_fetched = False
            # The synthesised body has no MERGE-SELF line; the same head's observation does.
            merge_self = rec.last_observed_merge_self
            actual_msg_id = head_msg_id
            thread_status = rec.last_observed_status
            posted_at = CACHED_TOKEN_POSTED_AT
        else:
            fetched = await _fetch_head_body(mcp, project, thread_id)
            if fetched is None:
                # Fail-open: an unfetchable body -> UNRESOLVED -> decide() launches. The
                # candidate keeps its probe-reported head_msg_id for the verdict; the decision
                # still routes through the two-stage judgment on the empty token.
                head_body = ""
                head_fetched = False
                # Unread head: no class evidence, so ``normal`` (turn_class module docstring).
                merge_self = False
                actual_msg_id = head_msg_id
                # PR #364 gate: the body is unknown, but a status we already observed on THIS
                # head is still evidence — without it a known-resolved thread whose re-fetch
                # fails (TTL expiry) would fall open into a paid-for LAUNCH, the exact cost this
                # stage exists to stop. Only for the SAME head: a head that moved means the
                # thread took a message after we looked, so a "resolved" seen on the old head
                # no longer describes it — stay "" (fail-open) there.
                thread_status = (
                    rec.last_observed_status
                    if rec is not None
                    and head_msg_id
                    and rec.last_observed_head_msg_id == head_msg_id
                    else ""
                )
            else:
                actual_msg_id, head_body, thread_status, posted_at = fetched
                head_fetched = True
                merge_self = head_is_merge_self(head_body)

        v: Verdict = decide(
            now=now,
            head_msg_id=actual_msg_id,
            head_body=head_body,
            control_state=control_state,
            record=rec,
            thread_status=thread_status,
            posted_at=posted_at,
        )

        # Observation-only refresh. NEVER touches the launch baseline (that is the
        # commit-launch phase's job, applied to only ONE thread per tick). An operator release
        # was already applied to ``rec`` by ``_apply_releases``, before this loop; this refresh
        # carries it. Two guards:
        #
        #   1. head_fetched required: a synthesised empty body (fail-open) is not a real
        #      observation and must not overwrite the cache. commit_observation writing
        #      empty here would trip both the round-2 cache-poisoning failure and would
        #      re-open the round-4 disjunct-3 loop against an empty observation.
        #   2. rec is None allowed: commit_observation(record=None) mints an initial
        #      record with only observation fields set — a never-launched parked thread
        #      whose first evaluation is a SKIP now cache-hits on the next tick
        #      (naysayer round 2).
        if is_live and head_fetched:
            new_state[thread_id] = commit_observation(
                now=now,
                head_msg_id=actual_msg_id,
                token=parse_head_token(head_body, posted_at=posted_at),
                record=rec,
                thread_status=thread_status,
                merge_self=merge_self,
            )

        payload = verdict_to_json(v)
        payload["thread_id"] = thread_id
        payload["head_msg_id"] = actual_msg_id
        payload["head_fetched"] = head_fetched
        # Carried so the wrapper can name the status in its STALE SWEEP ENTRY line.
        payload["thread_status"] = thread_status
        # T-role-lane-starves-under-one-launch-per-tick: the role-lane ORDER class the sweep reads
        # (deploy/lib/SweepFairness.ps1 Get-SweepTurnClass). Order only; see turn_class.py.
        payload["turn_class"] = classify_turn(
            decision=v.decision, token=v.token, merge_self=merge_self
        )
        # LAUNCH decisions carry a self-describing commit-launch payload for the sweep to
        # feed back to ``commit-launch`` if it decides to actually start this thread.
        if v.decision is Decision.LAUNCH:
            payload["commit_launch_payload"] = _build_commit_launch_payload(
                thread_id=thread_id,
                head_msg_id=actual_msg_id,
                verdict=v,
                control_state=control_state,
                head_fetched=head_fetched,
                thread_status=thread_status,
                merge_self=merge_self,
            )
        verdicts.append(payload)

    return new_state, verdicts


def _apply_commit_launch(
    *,
    state_path: Path,
    payload: dict[str, Any],
    now: datetime,
    release_dir: Path | None = None,
) -> Record:
    """Apply a commit-launch payload to the state file for one thread.

    Called by the sweep AFTER it has received ``decide`` verdicts and chosen the single thread
    it will start. Writes the launch baseline (``last_launch_at``, ``launch_attempts``, etc.)
    for exactly that thread. Any other LAUNCH verdicts from the same ``decide`` batch that the
    sweep did NOT commit will re-evaluate freshly on the next tick — no phantom-launch. Called
    strictly BEFORE the conductor spawn so a mid-flight kill leaves the attempt counted (the
    session-start-before write contract, test #10).

    Payload is a plain dict (JSON-safe) exactly as ``decide`` emitted it — the sweep is
    expected to feed it back verbatim from the corresponding verdict's ``commit_launch_payload``
    field.
    """
    thread_id = str(payload.get("thread_id") or "")
    if not thread_id:
        raise ValueError("commit-launch payload missing thread_id")
    state = _load_state(state_path)
    prior = state.get(thread_id)
    # commit_launch drops the release journal, so a journal whose audit file is not written yet
    # would be lost with it. Refuse instead (design msg-11799 D4): decide writes the audit file,
    # and this check holds whatever the wrapper does with decide's exit code. Pinned by
    # tests/test_head_skip_release.py::test_commit_launch_refuses_while_the_audit_file_is_missing.
    # "Written" means an audit that matches the journal, not a path that exists (gate #701 r1 #5).
    if prior is not None and prior.release_journal is not None:
        root = release_dir if release_dir is not None else _default_release_dir(state_path)
        if not _audit_complete(root, prior.release_journal):
            rid = prior.release_journal.get("request_id")
            raise ValueError(
                f"commit-launch refused for {thread_id}: operator release {rid!r} is applied "
                "but no audit file matching its journal is written yet"
            )
    verdict = Verdict(
        decision=Decision.LAUNCH,
        reason="",  # not used by commit_launch
        token=str(payload.get("token") or ""),
        token_raw=payload.get("token_raw"),
        progressed=False,  # not used by commit_launch
        attempts_before=0,  # not used by commit_launch
        attempts_after=int(payload.get("attempts_after") or 0),
        delay=_ZERO_TIMEDELTA,  # not used by commit_launch
        eligible_at=None,  # not used by commit_launch
    )
    new_record = commit_launch(
        now=now,
        head_msg_id=str(payload.get("head_msg_id") or ""),
        verdict=verdict,
        control_state=str(payload.get("control_state") or ""),
        head_fetched=bool(payload.get("head_fetched", True)),
        prior_record=prior,
        thread_status=str(payload.get("thread_status") or ""),
        merge_self=payload.get("merge_self") is True,
    )
    state[thread_id] = new_record
    _save_state(state_path, state)
    return new_record


def _apply_revert_launch(*, state_path: Path, payload: dict[str, Any]) -> Record | None:
    """Restore the record a ``commit-launch`` replaced. Returns the restored record (or ``None``).

    Refuses (``ValueError``) when the thread's current record is no longer the one the launch
    committed: the state moved under us, and putting the old record back would erase that move.
    """
    thread_id = str(payload.get("thread_id") or "")
    if not thread_id:
        raise ValueError("revert-launch payload missing thread_id")
    committed = payload.get("record")
    if not isinstance(committed, dict):
        raise ValueError("revert-launch payload missing the committed record")
    prior_raw = payload.get("prior_record")
    if prior_raw is not None and not isinstance(prior_raw, dict):
        raise ValueError("revert-launch prior_record must be an object or null")
    state = _load_state(state_path)
    current = state.get(thread_id)
    expected = record_from_json(committed)
    if current is None or expected is None or record_to_json(current) != record_to_json(expected):
        raise ValueError(
            f"revert-launch refused for {thread_id}: the current record is not the committed one"
        )
    prior = record_from_json(prior_raw) if prior_raw is not None else None
    if prior is None:
        del state[thread_id]
    else:
        state[thread_id] = prior
    _save_state(state_path, state)
    return prior


#: The refusal verdicts of ``conductor.session_board.ClaimVerdict`` (every member but ``clear``),
#: and a holder uuid as the stop line carries it.
_REFUSAL_VERDICTS = frozenset(v.value for v in ClaimVerdict if v is not ClaimVerdict.CLEAR)
_HOLDER_UUID_RE = re.compile(r"^[0-9A-Za-z-]{1,64}$")
#: The holder classes of ``conductor.session_board``; anything else is recorded as ``unknown``.
_HOLDER_CLASSES = frozenset({HOLDER_LOCAL_ALIVE, HOLDER_LOCAL_DEAD, HOLDER_UNKNOWN})
#: The uuid recorded for a holder whose identifier did not validate: the holder is kept, so its
#: class still counts towards the next step, but its malformed identifier is not stored.
_HOLDER_UUID_INVALID = "?"


def _claim_refusal_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The refusal a ``claim_refused`` run named: ``claim_verdict`` and ``claim_holders``.

    T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3). ``claim_holders`` is the stop
    line's ``<uuid>:<class>,...`` token as the wrapper read it. A verdict outside the refusal
    members of ``ClaimVerdict`` makes the whole refusal ``None`` (pinned by
    tests/test_claim_refusal_reason.py::test_commit_terminal_payload_keeps_only_closed_vocabulary).
    No holder is ever dropped, so uncertainty is never lost: a holder whose uuid is not a
    uuid-like token is kept as ``?`` with its class, and a class outside the three holder classes
    reads ``unknown`` (pinned by
    tests/test_claim_refusal_reason.py::test_malformed_holder_keeps_its_class_in_the_diagnosis).
    """
    verdict = str(payload.get("claim_verdict") or "")
    if verdict not in _REFUSAL_VERDICTS:
        return None
    holders: list[dict[str, str]] = []
    for part in str(payload.get("claim_holders") or "").split(","):
        part = part.strip()
        if not part:
            continue
        uuid, _, klass = part.partition(":")
        if not _HOLDER_UUID_RE.match(uuid):
            uuid = _HOLDER_UUID_INVALID
        holders.append(
            {"uuid": uuid, "class": klass if klass in _HOLDER_CLASSES else HOLDER_UNKNOWN}
        )
    return {"verdict": verdict, "holders": holders}


def _apply_commit_terminal(*, state_path: Path, payload: dict[str, Any]) -> Record:
    """Apply a commit-terminal payload to the state file for one thread.

    ``head_msg_id`` is the id the conductor reported as ``last_msg`` — which, for the two stops
    that park a thread, is the message a human will open. On a self-handoff stop that is the
    conductor's own posted explanation (it posts, then stops on the posted id), and parking on
    THAT id is what makes the park correct: the next human message moves the head again.
    """
    thread_id = str(payload.get("thread_id") or "")
    if not thread_id:
        raise ValueError("commit-terminal payload missing thread_id")
    state = _load_state(state_path)
    new_record = commit_terminal(
        reason=str(payload.get("reason") or ""),
        head_msg_id=str(payload.get("head_msg_id") or ""),
        record=state.get(thread_id),
        claim_refusal=_claim_refusal_from_payload(payload),
    )
    state[thread_id] = new_record
    _save_state(state_path, state)
    return new_record


_ZERO_TIMEDELTA = timedelta(0)


# --- Operator release (design v3.1, msg-11801) ---------------------------------------------------

#: Operator release is on (follow-up to #701, Bohr msg-12320/msg-12326). The switch is kept so it
#: can be turned off again: while ``False``, ``request-release`` exits 2 before reading its payload
#: and creates nothing, and ``decide`` never calls :func:`_apply_releases`.
RELEASES_SHIPPED = True

_PENDING = "pending"
_APPLIED = "applied"
_REJECTED = "rejected"
#: A request id is used as a file name; anything else is rejected rather than joined into a path.
_REQUEST_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")


def _default_release_dir(state_path: Path) -> Path:
    return state_path.parent / "head_skip-release-requests"


def _release_dir_of(args: argparse.Namespace) -> Path:
    # ``getattr``: callers that build a Namespace by hand (tests of the older modes) omit it.
    explicit = getattr(args, "release_dir", None)
    if explicit:
        return Path(explicit)
    return _default_release_dir(Path(args.state_file))


def _write_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)


def _remove_quietly(path: Path) -> None:
    """Delete a pending request. Called only by :func:`_settle_pending` (INV-R1), after it has
    tied the file's current bytes to a complete outcome. A failure only leaves it for the next
    decide, whose intake finds the outcome and settles it again (INV-R2)."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"head_skip: release: could not remove {path}: {exc}", file=sys.stderr)


#: How much of an undecodable or non-object request file ``rejected/`` keeps as ``raw``.
_RAW_KEEP_BYTES = 64 * 1024
_REQ_OK = "ok"
_REQ_UNREADABLE = "unreadable"
_REQ_MALFORMED = "malformed"
#: The request fields that must be non-empty strings (design msg-11795 D1; gate #701 r1 #4).
_REQUIRED_STR_FIELDS = ("thread_id", "project", "expect_head_msg_id", "actor", "reason")


@dataclass(frozen=True)
class _RequestFile:
    """One ``*.json`` in a request directory, read once and classified (gate #701 r1 #2/#3).

    ``kind`` is :data:`_REQ_OK` (``data`` is the object), :data:`_REQ_UNREADABLE` (opening or
    reading raised ``OSError``: left where it is and read again next tick) or
    :data:`_REQ_MALFORMED` (not UTF-8, not JSON, or not an object: ``raw`` keeps its text).
    ``sha256`` is the hash of the bytes read (``None`` when they could not be read); every outcome
    records it as ``request_sha256``, which ties the outcome to those exact bytes (INV-R1).
    """

    path: Path
    kind: str
    data: dict[str, Any] | None = None
    why: str = ""
    raw: str | None = None
    sha256: str | None = None


def _read_request_file(path: Path) -> _RequestFile:
    try:
        blob = path.read_bytes()
    except OSError as exc:
        return _RequestFile(path, _REQ_UNREADABLE, why=f"{type(exc).__name__}: {exc}")
    sha = hashlib.sha256(blob).hexdigest()
    raw = blob[:_RAW_KEEP_BYTES].decode("utf-8", errors="backslashreplace")
    try:
        data = json.loads(blob.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return _RequestFile(path, _REQ_MALFORMED, why=f"not UTF-8: {exc}", raw=raw, sha256=sha)
    except json.JSONDecodeError as exc:
        return _RequestFile(path, _REQ_MALFORMED, why=f"not JSON: {exc}", raw=raw, sha256=sha)
    except (ValueError, RecursionError) as exc:
        # The decoder's own limits: an integer past ``sys.get_int_max_str_digits`` raises
        # ValueError, nesting past the recursion limit raises RecursionError (gate #701 r2 #2).
        why = f"not decodable JSON: {type(exc).__name__}: {exc}"
        return _RequestFile(path, _REQ_MALFORMED, why=why, raw=raw, sha256=sha)
    if not isinstance(data, dict):
        return _RequestFile(path, _REQ_MALFORMED, why="not a JSON object", raw=raw, sha256=sha)
    return _RequestFile(path, _REQ_OK, data=data, sha256=sha)


def _read_request_dir(root: Path, sub: str) -> list[_RequestFile]:
    """Every ``*.json`` in ``root/sub``, sorted by file name. Never raises.

    A file whose reading raises anything else is returned as :data:`_REQ_UNREADABLE` with the
    exception type: it stays where it is, and the other files are still read (gate #701 r2 #2).
    Nothing is printed here; the caller reports each entry once (gate #701 r3 advisory 3).
    """
    d = root / sub
    try:
        paths = sorted(d.glob("*.json")) if d.is_dir() else []
    except OSError as exc:
        print(f"head_skip: release: could not list {d}: {exc}", file=sys.stderr)
        return []
    out: list[_RequestFile] = []
    for p in paths:
        try:
            out.append(_read_request_file(p))
        except Exception as exc:  # one bad file must not stop the others
            out.append(_RequestFile(p, _REQ_UNREADABLE, why=f"{type(exc).__name__}: {exc}"))
    return out


def validate_release_request(req: dict[str, Any], stem: str) -> str | None:
    """Why ``req`` (read from ``<stem>.json``) is not a valid release request, or ``None``.

    The one acceptance rule, used by ``request-release`` before it writes a request and by
    ``decide`` before it applies one (gate #701 r1 #4): the id is the file name and a safe id,
    ``requested_at`` is ISO, every field of :data:`_REQUIRED_STR_FIELDS` is a ``str`` that is
    not blank, and ``reason`` is already in :func:`sanitize_release_reason` form.
    """
    rid = req.get("request_id")
    if not isinstance(rid, str) or rid != stem:
        return f"request_id {rid!r} does not match the file name {stem!r}"
    if not _REQUEST_ID_RE.match(stem):
        return f"file name {stem!r} is not a request id"
    at = req.get("requested_at")
    if not isinstance(at, str):
        return f"requested_at {at!r} is not a string"
    try:
        datetime.fromisoformat(at)
    except ValueError:
        return f"requested_at {at!r} is not an ISO time"
    for key in _REQUIRED_STR_FIELDS:
        value = req.get(key)
        if not isinstance(value, str):
            return f"{key} {value!r} is not a string"
        if not value.strip():
            return f"{key} is empty"
    reason = req["reason"]
    if reason != sanitize_release_reason(reason):
        return "reason is not in normalized form (one line, no backticks, capped)"
    return None


def _outcome_subs(root: Path, stem: str) -> list[str]:
    """Which of ``applied/<stem>.json`` and ``rejected/<stem>.json`` exist (INV-R2).

    ``lstat``, so a dangling link counts. A path whose existence cannot be told (any ``OSError``
    other than "not found") counts as present: the caller then writes nothing for that id and
    leaves its pending file alone.
    """
    return [sub for sub in (_APPLIED, _REJECTED) if _name_taken(root / sub, stem)]


def _reject(
    root: Path,
    pending_path: Path,
    why: str,
    now: datetime,
    *,
    request_sha256: str,
    request: dict[str, Any] | None = None,
    raw: str | None = None,
    conflicted: Collection[str],
) -> bool:
    """Write ``rejected/<stem>.json`` for the pending file read as ``request_sha256``, then settle
    it (:func:`_settle_pending`). Returns whether the pending file was settled.

    Never writes over an existing outcome for the id (INV-R2): if ``applied/`` or ``rejected/``
    already has one, nothing is written and the pending file stays.
    """
    rid = pending_path.stem
    present = _outcome_subs(root, rid)
    if present:
        print(
            f"head_skip: release {rid}: not rejected, {present[0]}/{rid}.json already exists; "
            "left pending",
            file=sys.stderr,
        )
        return False
    body: dict[str, Any] = dict(request or {})
    if request is None:
        body["raw"] = raw
    body.update(
        {
            "request_id": rid,
            "rejected_at": now.isoformat(),
            "rejection_reason": why,
            "request_sha256": request_sha256,
        }
    )
    try:
        _write_json_atomic(root / _REJECTED / f"{rid}.json", body)
    except OSError as exc:
        # The request stays pending and is judged again next tick; nothing in state moved.
        print(f"head_skip: release {rid}: could not write rejected: {exc}", file=sys.stderr)
        return False
    print(f"head_skip: release {rid} rejected: {why}", file=sys.stderr)
    return _settle_pending(root, pending_path, conflicted=conflicted)


def _write_applied(root: Path, journal: dict[str, Any], now: datetime) -> None:
    """Write ``applied/<request_id>.json`` from a journal. Raises ``OSError`` on failure."""
    rid = str(journal.get("request_id") or "")
    _write_json_atomic(
        root / _APPLIED / f"{rid}.json", {**journal, "audit_written_at": now.isoformat()}
    )


def _read_outcome(path: Path) -> dict[str, Any] | None:
    """An ``applied`` / ``rejected`` file as an object, or ``None`` if it is not a regular file
    holding a UTF-8 JSON object."""
    try:
        if not path.is_file():
            return None
    except OSError:
        # Not provably a regular file, so not an outcome (gate #701 r2 #2).
        return None
    f = _read_request_file(path)
    return f.data if f.kind == _REQ_OK else None


def _audit_complete(root: Path, journal: dict[str, Any]) -> bool:
    """Whether ``applied/<request_id>.json`` is the audit of ``journal``: a regular file, a UTF-8
    JSON object, and equal to the journal on every key the journal has (gate #701 r1 #5).

    The one test of "this release is audited", used by recovery in :func:`_apply_releases` and by
    ``commit-launch``'s refusal. A path that merely exists (empty, broken, a directory, another
    release's content) is not an audit.
    """
    rid = journal.get("request_id")
    if not isinstance(rid, str) or not _REQUEST_ID_RE.match(rid):
        return False
    audit = _read_outcome(root / _APPLIED / f"{rid}.json")
    return audit is not None and all(k in audit and audit[k] == v for k, v in journal.items())


#: The request fields a recorded outcome must repeat, each a ``str`` equal to the request's own
#: value, before it counts as that request's disposition (gate #701 r2 #1).
_DISPOSITION_KEYS = (
    "request_id",
    "thread_id",
    "project",
    "actor",
    "reason",
    "requested_at",
    "expect_head_msg_id",
)
#: The keys :func:`_reject` sets itself, over whatever the request held.
_REJECT_OWN_KEYS = frozenset({"request_id", "rejected_at", "rejection_reason", "request_sha256"})


def _is_iso_str(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_rejection_record(out: dict[str, Any], stem: str) -> bool:
    """The fields every :func:`_reject` output has: the id, an ISO ``rejected_at``, a non-blank
    ``rejection_reason`` and a ``request_sha256``."""
    why = out.get("rejection_reason")
    return (
        out.get("request_id") == stem
        and _is_iso_str(out.get("rejected_at"))
        and isinstance(why, str)
        and bool(why.strip())
        and isinstance(out.get("request_sha256"), str)
    )


def _is_complete_disposition(out: dict[str, Any] | None, req: dict[str, Any], sub: str) -> bool:
    """Whether ``out`` (read from ``sub/<request_id>.json``) records the outcome of ``req``.

    Every :data:`_DISPOSITION_KEYS` value is a ``str`` equal to ``req``'s, ``request_sha256`` is a
    string, and:

    - ``applied``: ``applied_at`` and ``audit_written_at`` are ISO strings and ``prior_record``
      is an object -- what :func:`_write_applied` writes;
    - ``rejected``: ``rejected_at`` is an ISO string and ``rejection_reason`` is a non-blank
      string -- what :func:`_reject` writes with ``request=req``.

    A matching id alone is correspondence, not a disposition. A ``rejected`` file that holds only
    ``raw`` (a request that was never parsed) does not repeat the fields, so it is not one either.
    Whether it is the outcome of the bytes now in ``pending/`` is :func:`_settle_pending`'s
    ``request_sha256`` check, not this one.
    """
    if not isinstance(out, dict):
        return False
    for key in _DISPOSITION_KEYS:
        value = out.get(key)
        if not isinstance(value, str) or value != req.get(key):
            return False
    if not isinstance(out.get("request_sha256"), str):
        return False
    if sub == _APPLIED:
        return (
            _is_iso_str(out.get("applied_at"))
            and _is_iso_str(out.get("audit_written_at"))
            and isinstance(out.get("prior_record"), dict)
        )
    why = out.get("rejection_reason")
    return _is_iso_str(out.get("rejected_at")) and isinstance(why, str) and bool(why.strip())


def _outcome_records(out: dict[str, Any], f: _RequestFile, sub: str) -> bool:
    """Whether ``out`` (from ``sub``) is a complete outcome of the request file ``f``, as read.

    - A valid request (:func:`validate_release_request`): :func:`_is_complete_disposition`.
    - A parsed object that is not a valid request: only a rejection, and exactly what
      :func:`_reject` writes with ``request=``: the rejection fields, and every other key of the
      request repeated with the same value.
    - A malformed file: only a rejection that holds ``raw`` and the rejection fields.
    """
    stem = f.path.stem
    if f.kind == _REQ_OK and f.data is not None:
        req = f.data
        if validate_release_request(req, stem) is None:
            return _is_complete_disposition(out, req, sub)
        return (
            sub == _REJECTED
            and _is_rejection_record(out, stem)
            and all(k in out and out[k] == v for k, v in req.items() if k not in _REJECT_OWN_KEYS)
        )
    if f.kind == _REQ_MALFORMED:
        return (
            sub == _REJECTED and isinstance(out.get("raw"), str) and _is_rejection_record(out, stem)
        )
    return False


def _settle_pending(root: Path, path: Path, *, conflicted: Collection[str]) -> bool:
    """Remove the pending file ``path`` if its outcome is on disk; the only remover (INV-R1).

    ``conflicted`` is this tick's journal/rejection conflicts (:func:`_journal_conflicts`,
    INV-R2a): a stem in it is never removed, whatever is on disk. The argument is required so
    that no caller can settle without having looked.

    Re-reads the file and removes it only if its current bytes hash to the ``request_sha256`` of
    the one outcome for its id (exactly one of ``applied/`` / ``rejected/``), and that outcome is
    complete for what the bytes hold (:func:`_outcome_records`). Anything else leaves the file, with
    one stderr line, and returns ``False``; the caller holds the thread when it knows it. Never
    raises. ``True`` also when the removal itself failed: the outcome is proven, and the next
    decide's intake settles the file again.
    """
    stem = path.stem
    try:
        f = _read_request_file(path)
        if stem in conflicted:
            why = "a release journal and a rejection both name this id (INV-R2a)"
        elif f.kind == _REQ_UNREADABLE or f.sha256 is None:
            why = f"unreadable: {f.why}"
        else:
            subs = _outcome_subs(root, stem)
            if len(subs) != 1:
                why = f"{len(subs)} outcome files for this id, not one"
            else:
                out = _read_outcome(root / subs[0] / f"{stem}.json")
                if out is None:
                    why = f"{subs[0]}/{stem}.json is not a JSON object"
                elif out.get("request_sha256") != f.sha256:
                    why = f"its bytes are not the ones {subs[0]}/{stem}.json records"
                elif not _outcome_records(out, f, subs[0]):
                    why = f"{subs[0]}/{stem}.json is not a complete outcome of it"
                else:
                    _remove_quietly(path)
                    return True
    except Exception as exc:  # judging one file never stops the sweep
        why = f"settling it raised {type(exc).__name__}: {exc}"
    print(f"head_skip: release: {path} left pending: {why}", file=sys.stderr)
    return False


def _outcome_settles(root: Path, rid: str, req: dict[str, Any]) -> bool | None:
    """Whether a pending request already has its outcome on disk.

    ``True``: exactly one of ``applied/<rid>.json`` / ``rejected/<rid>.json`` exists and holds a
    complete disposition of this request (:func:`_is_complete_disposition`); the caller then
    settles the file (:func:`_settle_pending`, which also checks the bytes). ``False``: neither
    exists. ``None``: one exists but does not hold one, or both exist; the caller leaves the
    pending file and the thread alone this tick, for the operator to resolve (gate #701 r2 #1).
    """
    subs = _outcome_subs(root, rid)
    if not subs:
        return False
    if len(subs) != 1:
        return None
    path = root / subs[0] / f"{rid}.json"
    return True if _is_complete_disposition(_read_outcome(path), req, subs[0]) else None


def _journal_conflicts(state: dict[str, Record], root: Path, *, report: bool) -> dict[str, str]:
    """Request ids that a saved ``release_journal`` names and ``rejected/`` also holds, mapped to
    the journal's thread (INV-R2a, Bohr msg-12322 / msg-12324).

    The journal says the release was applied; the rejection says it was not. Neither is settled
    here: for every such id this tick writes no ``applied/`` file, keeps the journal, leaves the
    pending file and both outcome files exactly as they are, and applies no new release to the
    journal's thread. Every record in ``state`` is looked at, not only this decide's candidates,
    because intake reads every pending file. ``report`` prints one stderr line per id.
    """
    out: dict[str, str] = {}
    # A journal without a valid request_id is not named here; step 1 raises on it for a candidate.
    for rid, thread_id in _journal_ids(state).items():
        if _REJECTED in _outcome_subs(root, rid):
            out[rid] = thread_id
            if report:
                print(
                    f"head_skip: release {rid}: journal and rejection both present; not reconciled",
                    file=sys.stderr,
                )
    return out


def _journal_ids(state: dict[str, Record]) -> dict[str, str]:
    """Every request id a saved ``release_journal`` names, mapped to its thread (gate #705 r1 #1).

    The one place that decides which journal ids count; :func:`_journal_conflicts` is its subset.
    Intake never judges a pending file with one of these names: it settles it (hash-checked,
    :func:`_settle_pending`) only once the journal's own audit is complete
    (:func:`_audit_complete`), and otherwise leaves it for step 1, which repairs the audit first
    (gate #705 r2 #1). So the
    sweep does not write a rejection for a release it has already applied (INV-R2), and does not
    settle a pending file against an outcome the journal does not record. Pinned by
    ``tests/test_head_skip_release.py::test_r2a_journal_pending_malformed_is_not_rejected``
    (malformed and invalid parameters) and
    ``::test_r2a_reserved_pending_is_not_settled_against_a_foreign_audit`` (``ok`` and
    ``fails`` first-read parameters).
    """
    out: dict[str, str] = {}
    for thread_id, rec in state.items():
        journal = rec.release_journal if rec is not None else None
        rid = journal.get("request_id") if journal is not None else None
        if isinstance(rid, str) and _REQUEST_ID_RE.match(rid):
            out[rid] = thread_id
    return out


class _ReleaseAuditError(Exception):
    """An applied release whose audit file could not be written: decide must exit 1."""


def _thread_of(f: _RequestFile) -> str | None:
    tid = f.data.get("thread_id") if isinstance(f.data, dict) else None
    return tid if isinstance(tid, str) and tid else None


def _apply_releases(
    *,
    project: str,
    thread_ids: list[str],
    state: dict[str, Record],
    root: Path,
    now: datetime,
) -> tuple[dict[str, Record], list[str]]:
    """Complete unaudited releases, then apply at most one pending request per thread.

    Runs before the candidates are evaluated, on the state ``decide`` is about to write once.
    Returns the new state and the thread ids whose release was applied in it (their ``applied``
    files are written by :func:`_finish_releases` AFTER the state write). Raises
    :class:`_ReleaseAuditError` when an earlier release's audit file cannot be written: the
    caller exits 1 without writing state, and the journal stays for the next tick.

    Only ``thread_ids`` (this decide's candidates, i.e. not held or quarantined) are touched, each
    once however often it is listed (gate #701 r1 #1). Recovery reads only ``state`` -- what is
    saved on disk -- never a journal made in this call, so no audit is written before the state
    write that carries its release.

    Bohr msg-12254: INV-R1 -- a pending file is removed only by :func:`_settle_pending`. INV-R2 --
    a pending file whose id already has an outcome is only settled, never judged again. INV-R3 --
    while any pending file in the scan cannot be identified (unreadable, or judging it raised
    before its thread was known), no new release is applied to any thread this tick. INV-R2a
    (msg-12324) -- an id named by a saved journal and by ``rejected/`` is left whole for the tick
    (:func:`_journal_conflicts`).
    """
    new_state = dict(state)
    conflicted = _journal_conflicts(state, root, report=True)
    reserved = _journal_ids(state)
    applied_now: list[str] = []
    mine_by_thread: dict[str, list[tuple[str, str, Path, dict[str, Any], str]]] = {}
    #: Threads with a request that could not be judged or settled: none applied this tick.
    held_threads: set[str] = set(conflicted.values())
    #: Pending files that could not be identified (INV-R3): no new release this tick.
    scan_blocked: list[str] = []
    for f in _read_request_dir(root, _PENDING):
        # One file's failure never stops the others (gate #701 r2 #2, Bohr msg-12249 F3). The
        # guard covers only reading, judging and settling a request file, not step 1 or the
        # release itself.
        try:
            if f.kind == _REQ_UNREADABLE:
                # Possibly a passing lock: keep it and read it again next tick (gate #701 r1 #2).
                # Registered before the INV-R2a skip below, so an unreadable file holds every new
                # release even when its id is conflicted (INV-R3, gate #705 r1 #3).
                scan_blocked.append(f.path.name)
                print(
                    f"head_skip: release: {f.path} left pending, unreadable: {f.why}",
                    file=sys.stderr,
                )
                # A reserved id (named by a saved journal) is never settled here: the reread in
                # _settle_pending may succeed and match a foreign audit, so it is left for step 1,
                # which settles it against the journal's own audit (gate #705 r3 #1). Pinned by
                # tests/test_head_skip_release.py
                # ::test_r2a_reserved_pending_is_not_settled_against_a_foreign_audit[fails]
                if (
                    f.path.stem not in conflicted
                    and f.path.stem not in reserved
                    and _outcome_subs(root, f.path.stem)
                ):
                    _settle_pending(root, f.path, conflicted=conflicted)
                continue
            if f.path.stem in conflicted:
                continue  # INV-R2a: not settled, rejected or applied; reported above
            if f.path.stem in reserved:
                # A saved journal names this id: never judged or rejected here, whatever its bytes
                # (gate #705 r1 #1). Settled here only once the journal's own audit is complete
                # (gate #705 r2 #1); otherwise step 1 repairs the audit and settles it then. A file
                # that cannot be settled against the complete audit holds the thread.
                owner_tid = reserved[f.path.stem]
                owner_rec = state.get(owner_tid)
                journal_of = owner_rec.release_journal if owner_rec is not None else None
                if (
                    journal_of is not None
                    and _audit_complete(root, journal_of)
                    and not _settle_pending(root, f.path, conflicted=conflicted)
                ):
                    held_threads.add(owner_tid)
                continue
            if f.kind == _REQ_OK and f.data is not None:
                owner = f.data.get("project")
                if isinstance(owner, str) and owner.strip() and owner != project:
                    continue  # another project's decide judges it
            sha = f.sha256 or ""
            if _outcome_subs(root, f.path.stem):
                # INV-R2: it already has an outcome. Settle it; never judge it again.
                removed = _settle_pending(root, f.path, conflicted=conflicted)
                if not removed and (tid := _thread_of(f)) is not None:
                    held_threads.add(tid)
                continue
            if f.kind == _REQ_MALFORMED or f.data is None:
                _reject(
                    root, f.path, f.why, now, request_sha256=sha, raw=f.raw, conflicted=conflicted
                )
                continue
            req = f.data
            why = validate_release_request(req, f.path.stem)
            if why is not None:
                gone = _reject(
                    root, f.path, why, now, request_sha256=sha, request=req, conflicted=conflicted
                )
                if not gone and (tid := _thread_of(f)) is not None:
                    held_threads.add(tid)
                continue
            mine_by_thread.setdefault(req["thread_id"], []).append(
                (req["requested_at"], f.path.stem, f.path, req, sha)
            )
        except Exception as exc:  # see the comment above the try
            tid = _thread_of(f)
            if tid is not None:
                held_threads.add(tid)
            else:
                scan_blocked.append(f.path.name)
            print(
                f"head_skip: release: {f.path} left pending, judging it raised "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    if scan_blocked:
        print(
            "head_skip: release: no new release is applied this tick, pending file(s) that "
            f"cannot be identified: {', '.join(scan_blocked)}",
            file=sys.stderr,
        )
    for thread_id in dict.fromkeys(thread_ids):
        rec = state.get(thread_id)
        # 1. An earlier release saved in state but not yet audited: audit it from its journal.
        #    Never re-applied -- the journal keeps the first prior_record and applied_at. This is
        #    the one write over an existing outcome (INV-R2). Its pending file is then settled
        #    against this audit, below (INV-R1).
        if rec is not None and rec.release_journal is not None:
            journal = rec.release_journal
            rid = journal.get("request_id")
            if not isinstance(rid, str) or not _REQUEST_ID_RE.match(rid):
                raise _ReleaseAuditError(f"release journal on {thread_id} has no valid request_id")
            if rid in conflicted:
                pass  # INV-R2a: never written over a rejection; reported above
            else:
                if not _audit_complete(root, journal):
                    try:
                        _write_applied(root, journal, now)
                    except OSError as exc:
                        raise _ReleaseAuditError(
                            f"release {rid} on {thread_id}: audit file not written: {exc}"
                        ) from exc
                # Intake settled this id's pending file only if the audit was already complete;
                # otherwise it left it. Settle what is still there against the audit now complete,
                # hash-checked (INV-R1). One it cannot settle holds the thread.
                pending = root / _PENDING / f"{rid}.json"
                if _name_taken(root / _PENDING, rid) and not _settle_pending(
                    root, pending, conflicted=conflicted
                ):
                    held_threads.add(thread_id)
        # 2. At most one new request per thread per state write (msg-11801 D2), and only once
        #    the previous journal is audited (step 1 returned, so it is).
        if thread_id in held_threads:
            print(
                f"head_skip: release: {thread_id} not released this tick, one of its requests "
                "could not be judged or settled",
                file=sys.stderr,
            )
            continue
        for _at, rid, path, req, sha in sorted(
            mine_by_thread.get(thread_id, []), key=lambda t: t[:2]
        ):
            try:
                if not path.exists():
                    continue
                settled = _outcome_settles(root, rid, req)
            except Exception as exc:  # one request file, as in the intake loop
                print(
                    f"head_skip: release {rid}: left pending, checking its outcome raised "
                    f"{type(exc).__name__}: {exc}; {thread_id} not released this tick",
                    file=sys.stderr,
                )
                break
            if settled is None:
                print(
                    f"head_skip: release {rid}: an outcome file exists but does not match the "
                    f"request; left pending, {thread_id} not released this tick",
                    file=sys.stderr,
                )
                break
            if settled:
                if _settle_pending(root, path, conflicted=conflicted):
                    continue
                print(f"head_skip: release: {thread_id} not released this tick", file=sys.stderr)
                break
            why = release_precondition_failure(rec, req["expect_head_msg_id"])
            if why is not None:
                if _reject(
                    root, path, why, now, request_sha256=sha, request=req, conflicted=conflicted
                ):
                    continue
                print(f"head_skip: release: {thread_id} not released this tick", file=sys.stderr)
                break
            if scan_blocked:
                break  # INV-R3; the reason is printed once above
            assert rec is not None  # release_precondition_failure rejects a missing record
            prior_journal = rec.release_journal
            journal = {
                "request_id": rid,
                "project": project,
                "thread_id": thread_id,
                "actor": req["actor"],
                "reason": req["reason"],
                "requested_at": req["requested_at"],
                "expect_head_msg_id": req["expect_head_msg_id"],
                # The bytes this release was judged on (INV-R1): the pending file is removed only
                # while it still holds them.
                "request_sha256": sha,
                "applied_at": now.isoformat(),
                # The previous release, if any, by id only: its own audit is complete (step 1),
                # so nesting its journal here would only copy history (gate #701 r1 #8).
                "prior_record": record_to_json(replace(rec, release_journal=None)),
                "prior_release_request_id": (
                    prior_journal.get("request_id") if prior_journal is not None else None
                ),
            }
            new_state[thread_id] = operator_release(record=rec, journal=journal)
            applied_now.append(thread_id)
            break
    return new_state, applied_now


def _finish_releases(
    *, applied_now: list[str], state: dict[str, Record], root: Path, now: datetime
) -> list[str]:
    """After the state write: write each new release's audit file, then settle its request.

    Returns the errors; any error means decide exits 1 (the wrapper then aborts the tick, and
    ``commit-launch`` refuses the thread regardless), and the next decide completes the audit
    from the journal. A pending file that is not settled is not an error: the audit is complete,
    and the next decide's intake settles it, or leaves it for the operator if its bytes changed.
    """
    errors: list[str] = []
    # Recomputed from the state just written; quiet, because the intake already reported them.
    conflicted = _journal_conflicts(state, root, report=False)
    for thread_id in applied_now:
        rec = state.get(thread_id)
        if rec is None or rec.release_journal is None:
            continue
        rid = str(rec.release_journal.get("request_id") or "")
        if rid in conflicted:
            # A rejection visible when this function took its snapshot (above): INV-R2a writes no
            # audit for it (gate #705 r1 #2). One created after the snapshot is not seen; outcome
            # files are restored by hand only while the sweep is stopped (gate #705 r2 #2).
            # Journal and files stay; decide exits 1. Pinned by
            # tests/test_head_skip_release.py::test_r2a_rejection_before_finish_writes_no_audit.
            print(
                f"head_skip: release {rid}: journal and rejection both present; not reconciled",
                file=sys.stderr,
            )
            errors.append(
                f"release {rid} on {thread_id}: audit not written, a rejection names it (INV-R2a)"
            )
            continue
        try:
            _write_applied(root, rec.release_journal, now)
        except OSError as exc:
            errors.append(f"release {rid} on {thread_id}: audit file not written: {exc}")
            continue
        print(
            f"head_skip: release {rid} applied to {thread_id} "
            f"(actor={rec.release_journal.get('actor')})",
            file=sys.stderr,
        )
        _settle_pending(root, root / _PENDING / f"{rid}.json", conflicted=conflicted)
    return errors


def _main_decide(args: argparse.Namespace) -> int:
    # Candidates: file or stdin. Both must be JSON arrays.
    try:
        if args.candidates:
            candidates_raw = Path(args.candidates).read_text(encoding="utf-8")
        else:
            candidates_raw = sys.stdin.read()
        candidates = json.loads(candidates_raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"head_skip: candidates input unreadable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(candidates, list):
        print("head_skip: candidates must be a JSON array", file=sys.stderr)
        return 1

    state_path = Path(args.state_file)
    state = _load_state(state_path)
    now = _resolve_now(args.now_iso)
    is_live = args.mode != REPORT_MODE_VALUE

    # Operator releases (design v3.1). Applied here, before evaluation, so the released record is
    # what this tick decides on and the release lands in the same single write. Report mode
    # applies nothing and writes nothing.
    # While ``RELEASES_SHIPPED`` is False nothing below runs, so pending / applied / rejected and
    # the records' release fields are left exactly as they are.
    release_root = _release_dir_of(args)
    applied_now: list[str] = []
    if is_live and RELEASES_SHIPPED:
        thread_ids = [
            str(c.get("thread_id") or "")
            for c in candidates
            if isinstance(c, dict) and c.get("thread_id")
        ]
        try:
            state, applied_now = _apply_releases(
                project=args.project, thread_ids=thread_ids, state=state, root=release_root, now=now
            )
        except _ReleaseAuditError as exc:
            print(f"head_skip: decide failed: {exc}", file=sys.stderr)
            return 1

    new_state, verdicts = asyncio.run(
        _decide_all(
            project=args.project,
            candidates=candidates,
            state=state,
            now=now,
            mode=args.mode,
            url=args.url,
        )
    )

    if is_live:
        _save_state(state_path, new_state)
        errors = _finish_releases(
            applied_now=applied_now, state=new_state, root=release_root, now=now
        )
        if errors:
            for err in errors:
                print(f"head_skip: decide failed: {err}", file=sys.stderr)
            return 1

    print(
        json.dumps(
            {"mode": args.mode, "verdicts": verdicts},
            # Machine-read output: emit ASCII-only so the sweep wrapper's
            # ``ConvertFrom-Json`` can decode it under any stdout encoding.
            # msg-2292 D-3: ``errors="backslashreplace"`` on the stream is
            # not sufficient (produces ``\Uxxxxxxxx`` for astral chars,
            # which is not a JSON string escape).
            ensure_ascii=True,
        )
    )
    return 0


def _main_commit_launch(args: argparse.Namespace) -> int:
    # Payload from --payload (inline JSON) or --payload-file. Sweep passes back exactly the
    # commit_launch_payload sub-object it received in the corresponding decide verdict.
    try:
        if args.payload_file:
            payload_raw = Path(args.payload_file).read_text(encoding="utf-8")
        else:
            payload_raw = args.payload or sys.stdin.read()
        payload = json.loads(payload_raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"head_skip: commit-launch payload unreadable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(payload, dict):
        print("head_skip: commit-launch payload must be a JSON object", file=sys.stderr)
        return 1

    state_path = Path(args.state_file)
    now = _resolve_now(args.now_iso)
    try:
        # The record this launch replaces — printed as ``prior_record`` for revert-launch. The
        # sweep is the state file's single writer, so nothing moves between this read and the
        # commit below.
        prior_record = _load_state(state_path).get(str(payload.get("thread_id") or ""))
        new_record = _apply_commit_launch(
            state_path=state_path, payload=payload, now=now, release_dir=_release_dir_of(args)
        )
    except ValueError as exc:
        print(f"head_skip: commit-launch failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "mode": "commit-launch",
                "thread_id": payload.get("thread_id", ""),
                "record": record_to_json(new_record),
                # What revert-launch restores if the session never starts (dirty clone, exit 8).
                "prior_record": (
                    record_to_json(prior_record) if prior_record is not None else None
                ),
            },
            # Machine-read output — see comment on the decide-mode print
            # above (msg-2292 D-3).
            ensure_ascii=True,
        )
    )
    return 0


def _main_revert_launch(args: argparse.Namespace) -> int:
    try:
        if args.payload_file:
            payload_raw = Path(args.payload_file).read_text(encoding="utf-8")
        else:
            payload_raw = args.payload or sys.stdin.read()
        payload = json.loads(payload_raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"head_skip: revert-launch payload unreadable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(payload, dict):
        print("head_skip: revert-launch payload must be a JSON object", file=sys.stderr)
        return 1
    try:
        restored = _apply_revert_launch(state_path=Path(args.state_file), payload=payload)
    except ValueError as exc:
        print(f"head_skip: revert-launch failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "mode": "revert-launch",
                "thread_id": payload.get("thread_id", ""),
                "record": record_to_json(restored) if restored is not None else None,
            },
            ensure_ascii=True,
        )
    )
    return 0


def _main_commit_terminal(args: argparse.Namespace) -> int:
    try:
        if args.payload_file:
            payload_raw = Path(args.payload_file).read_text(encoding="utf-8")
        else:
            payload_raw = args.payload or sys.stdin.read()
        payload = json.loads(payload_raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"head_skip: commit-terminal payload unreadable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(payload, dict):
        print("head_skip: commit-terminal payload must be a JSON object", file=sys.stderr)
        return 1

    try:
        new_record = _apply_commit_terminal(state_path=Path(args.state_file), payload=payload)
    except ValueError as exc:
        print(f"head_skip: commit-terminal failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "mode": "commit-terminal",
                "thread_id": payload.get("thread_id", ""),
                "record": record_to_json(new_record),
            },
            ensure_ascii=True,
        )
    )
    return 0


def _new_request_id() -> str:
    """A fresh request id: 128 bits from the OS CSPRNG (INV-W, Bohr msg-12326 Obj-8-2).

    The design assumes such an id never repeats over the deployment's lifetime. The existence
    check in :func:`_main_request_release` catches a collision only with a name still present in
    ``pending/``, ``applied/`` or ``rejected/``; a collision with a withdrawn name is not detected,
    and that negligible risk is accepted, so no record of withdrawn ids is kept.
    """
    return secrets.token_hex(16)


def _publish_request(pending_dir: Path, rid: str, request: dict[str, Any]) -> int:
    """Publish ``request`` as ``pending/<rid>.json`` without ever replacing a file (INV-W).

    The whole payload goes to ``pending/.<rid>.tmp`` (not ``*.json``, so intake and
    ``list-releases`` never see it), is flushed, fsynced and closed, and is then published with
    ``os.link``, which fails if the target exists. A successful link is the commit point
    (msg-12326 Obj-8-1): before it, any ``OSError`` returns 2 with "request not published" and a
    best-effort removal of the temp file if this call created it; after it, the request is
    printed and 0 is returned whatever removing the temp file does (one stderr warning at most).
    Pinned by
    ``tests/test_head_skip_release.py::test_w_temp_removed_before_link_is_not_published``,
    ``::test_w_temp_removed_after_link_still_exits_0`` and
    ``::test_w_permission_error_after_link_still_exits_0``.
    """
    final = pending_dir / f"{rid}.json"
    tmp = pending_dir / f".{rid}.tmp"
    blob = (json.dumps(request, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    #: Set only once ``open(tmp, "xb")`` has succeeded: a temp file this call did not create is
    #: never removed by it (gate #705 r1 #4). Pinned by
    #: ``tests/test_head_skip_release.py::test_w_existing_temp_is_not_removed``.
    created = False
    try:
        pending_dir.mkdir(parents=True, exist_ok=True)
        with open(tmp, "xb") as fh:
            created = True
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, final)
    except OSError as exc:
        print(
            f"head_skip: request-release: request not published ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        try:
            if created:
                tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_exc:
            print(
                f"head_skip: request-release: could not remove {tmp}: {cleanup_exc}",
                file=sys.stderr,
            )
        return 2
    # Published. Nothing below may turn this into a failure.
    try:
        tmp.unlink()
    except OSError as exc:
        print(
            f"head_skip: request-release: published, but {tmp} was not removed "
            f"({type(exc).__name__}: {exc}); delete it during offline maintenance",
            file=sys.stderr,
        )
    print(json.dumps({"mode": "request-release", "request": request}, ensure_ascii=True))
    return 0


def _main_request_release(args: argparse.Namespace) -> int:
    """Drop one release request into ``pending/``. Never writes ``head_skip.json``.

    Refused (exit 2, before the payload is read, nothing created) while ``RELEASES_SHIPPED`` is
    False. The id is made here and never taken from the caller (INV-W): a payload carrying
    ``request_id`` exits 2, and so does an id already present in ``pending/``, ``applied/`` or
    ``rejected/``. Publication is :func:`_publish_request`.
    """
    if not RELEASES_SHIPPED:
        print(
            "head_skip: request-release refused: operator release is not available in this "
            "release; nothing was written",
            file=sys.stderr,
        )
        return 2
    try:
        if args.payload_file:
            payload_raw = Path(args.payload_file).read_text(encoding="utf-8")
        else:
            payload_raw = args.payload or sys.stdin.read()
        payload = json.loads(payload_raw)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"head_skip: request-release payload unreadable: {exc}", file=sys.stderr)
        return 1
    if not isinstance(payload, dict):
        print("head_skip: request-release payload must be a JSON object", file=sys.stderr)
        return 1
    if "request_id" in payload:
        print(
            "head_skip: request-release refused: the payload carries request_id; the id is made "
            "by request-release itself (INV-W); nothing was written",
            file=sys.stderr,
        )
        return 2
    wrong_type = [k for k in _REQUIRED_STR_FIELDS if not isinstance(payload.get(k, ""), str)]
    if wrong_type:
        print(f"head_skip: request-release: field(s) not a string: {wrong_type}", file=sys.stderr)
        return 1
    fields = {k: str(payload.get(k, "")).strip() for k in _REQUIRED_STR_FIELDS}
    fields["reason"] = sanitize_release_reason(fields["reason"])
    missing = [k for k, v in fields.items() if not v]
    if missing:
        print(f"head_skip: request-release: required field(s) empty: {missing}", file=sys.stderr)
        return 1
    # An early, read-only check so a wrong head fails at the operator's prompt. decide judges it
    # again when it applies the request; this read decides nothing.
    record = _load_state(Path(args.state_file)).get(fields["thread_id"])
    why = release_precondition_failure(record, fields["expect_head_msg_id"])
    if why is not None:
        print(f"head_skip: request-release refused: {why}", file=sys.stderr)
        return 1
    now = _resolve_now(args.now_iso)
    request = {"request_id": _new_request_id(), "requested_at": now.isoformat(), **fields}
    # The same rule decide applies before it uses a request (gate #701 r1 #4).
    invalid = validate_release_request(request, request["request_id"])
    if invalid is not None:
        print(f"head_skip: request-release: invalid request: {invalid}", file=sys.stderr)
        return 1
    root = _release_dir_of(args)
    rid = request["request_id"]
    taken = [sub for sub in (_PENDING, _APPLIED, _REJECTED) if _name_taken(root / sub, rid)]
    if taken:
        print(
            f"head_skip: request-release refused: {taken[0]}/{rid}.json already exists; nothing "
            "was written",
            file=sys.stderr,
        )
        return 2
    return _publish_request(root / _PENDING, rid, request)


def _name_taken(d: Path, rid: str) -> bool:
    """Whether ``d/<rid>.json`` exists (``lstat``); a path that cannot be checked is taken."""
    try:
        (d / f"{rid}.json").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _main_list_releases(args: argparse.Namespace) -> int:
    """Print pending / applied / rejected requests. Read-only; never fails on a bad file."""
    root = _release_dir_of(args)
    out: dict[str, Any] = {"mode": "list-releases"}
    for sub in (_PENDING, _APPLIED, _REJECTED):
        entries: list[dict[str, Any]] = []
        for f in _read_request_dir(root, sub):
            try:
                if f.kind == _REQ_OK and f.data is not None:
                    # Checked here, so one entry the encoder refuses cannot fail the whole print.
                    json.dumps(f.data, ensure_ascii=True)
                    entries.append(f.data)
                elif f.kind == _REQ_UNREADABLE:
                    entries.append({"file": f.path.name, "unreadable": True, "error": f.why})
                else:
                    entries.append({"file": f.path.name, "malformed": f.why})
            except Exception as exc:  # one bad file never fails the listing
                entries.append({"file": f.path.name, "error": f"{type(exc).__name__}: {exc}"})
        out[sub] = entries
    print(json.dumps(out, ensure_ascii=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="")
    parser.add_argument(
        "--candidates",
        default=None,
        help="path to a JSON file of candidates; omit to read from stdin (decide mode only)",
    )
    parser.add_argument(
        "--state-file",
        required=True,
        help="path to head_skip.json (JSON object keyed by thread_id)",
    )
    parser.add_argument(
        "--mode",
        default="decide",
        choices=(
            "decide",
            "commit-launch",
            "revert-launch",
            "commit-terminal",
            "request-release",
            "list-releases",
            REPORT_MODE_VALUE,
        ),
        help=(
            "decide: batch-evaluate, emit verdicts, refresh observation; it would first apply "
            "a queued operator release for a candidate (reset launches_same_head to 0 and clear "
            "the terminal stop); commit-launch: apply launch "
            "baseline for one thread; "
            "revert-launch: undo one commit-launch whose session never started; "
            "commit-terminal: record (or clear) one thread's terminal stop after the session "
            "returns; request-release: queue one operator release request (fresh request id); "
            "list-releases: print release requests; "
            "report: dry-run decide (never touch state)"
        ),
    )
    parser.add_argument(
        "--release-dir",
        default=None,
        help="operator release requests (default: head_skip-release-requests beside --state-file)",
    )
    parser.add_argument(
        "--url", default=None, help="magickit MCP URL (default: in-code/env default)"
    )
    parser.add_argument(
        "--payload",
        default=None,
        help=(
            "inline JSON payload for commit-launch / commit-terminal "
            "(alternative: --payload-file or stdin)"
        ),
    )
    parser.add_argument(
        "--payload-file",
        default=None,
        help="path to a JSON file with the commit-launch / commit-terminal payload",
    )
    parser.add_argument(
        "--now-iso",
        default=None,
        help="override the current UTC time (ISO 8601); tests only",
    )
    args = parser.parse_args()

    if args.mode == "commit-launch":
        return _main_commit_launch(args)
    if args.mode == "revert-launch":
        return _main_revert_launch(args)
    if args.mode == "commit-terminal":
        return _main_commit_terminal(args)
    if args.mode == "request-release":
        return _main_request_release(args)
    if args.mode == "list-releases":
        return _main_list_releases(args)
    # decide (default) or report
    if not args.project:
        print("head_skip: --project is required in decide/report mode", file=sys.stderr)
        return 1
    return _main_decide(args)


def _resolve_now(override: str | None) -> datetime:
    if override:
        try:
            parsed = datetime.fromisoformat(override)
        except ValueError:
            print(f"head_skip: --now-iso not parseable: {override}", file=sys.stderr)
            raise SystemExit(1) from None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC)


if __name__ == "__main__":
    raise SystemExit(main())
