"""JSONL decisions log — the single append-only surface for admission events.

The decisions log is a single append-only JSONL file, one event per line,
carrying every ``kind`` from :class:`~spirrow_mindwire.tier_c_admission_gate.LogKind`.
The design rationale in msg-3708 §2 (Bohr) and msg-3648 v1 §4 (Bohr) is
"single source of truth per file": no separate ledgers for bounces, label
migrations, and unsure admits — one physical file with a ``kind`` field per
row does the work of any number of conceptual ledgers.

Two writer classes exist by design (msg-3702 §3 書き出しマトリクス):

* **Infra sources** — the admission gate itself, the pre_gate_dispatcher,
  and the pr_gate_relay's `DEFERRED` path — call :func:`append_log_entry`
  directly. These sources emit structured
  :class:`~spirrow_mindwire.tier_c_admission_gate.LogEntry` values, so a
  direct API call is strictly better than emitting a text form and re-
  parsing it. Any indirection here would be the "hybrid & dual-management"
  bug Einstein flagged in msg-3701.

* **Workspace source** — the roles in :data:`DECISION_LOG_AUTHOR_ROLES`
  (proposer and implementer, both LLM). They emit ``DECIDED:`` /
  ``DEFERRED:`` grammar prefixes as free-text lines in their messages;
  the conductor's extraction step reads them with
  :func:`scan_decision_lines` and calls :func:`append_log_entries` with
  the same :class:`~spirrow_mindwire.tier_c_admission_gate.LogEntry`
  shape. The allowlist keeps out infra authors (``pr-gate-relay``, whose
  instruction text quotes the grammar) and quoting authors (the
  naysayer), so their messages cannot leak through the LLM-oriented
  parser as false-positive events (msg-3702 §1). msg-5657 widened it to
  the proposer, because design-time choices are §2.6 discretionary
  decisions too.

Decision-line grammar (msg-5657)
--------------------------------

A decision line is a line that **starts** with ``DECIDED:`` or
``DEFERRED:`` (leading spaces / tabs allowed) and reads
``<prefix> <what> — <reason>``. It is split at the first em dash ``—``,
and both sides must be non-empty. A prefix in the middle of a sentence,
inside backticks, behind a ``>`` quote marker, or inside a fenced code
block does not make a decision line. A line that has the prefix but no
non-empty ``what`` / ``reason`` around a ``—`` is *malformed*: it is
never logged, and it is returned separately so the caller can count it
instead of dropping it silently. :func:`scan_decision_lines` and
:data:`DECISION_LOG_AUTHOR_ROLES` are the single definition that both
the conductor and the §3 acceptance scan (U4b) use, so the log and a
recount from message bodies cannot apply different rules.

Precedent citations (T-discretion-precedents-inject-into-role-turns PR-2)
-----------------------------------------------------------------------

A decision line may end its reason with ``PRECEDENT: <id>@v<n>`` (rev.1 D-3, Bohr msg-11551). The
line shape above is unchanged and ``reason`` keeps the citation verbatim, so the row key and the
U4b recount are what they were. The citation becomes extra columns, matched against the rows the
post's own ``<!-- precedents: … -->`` marker says were injected; a citation that does not match is
written with ``precedent_unresolved: true`` and its cause, never dropped (msg-11771). A naysayer
line that cites a precedent becomes a ``PRECEDENT_BY_NAYSAYER`` row (rev.2 Obj-1-4). Nothing here
sends anything to magickit: that is PR-4, after magickit's B-7 contract.

RETRY store
-----------

:func:`build_retry_lookup` returns the ``retry_lookup`` callable the
admission gate wants, scanning the log for the most recent ``BOUNCED``
entry with a given ``uuid`` and confirming no subsequent ``RETRY_ADMIT``
resolved it. The log is expected to be small enough (bounces are rare)
that a full scan per lookup is cheaper than a separate index, and
correctness on a small file beats a stale index every time — the
observability tag was measuring hundreds of events across a whole
month (msg-3630 §1). If the file ever grows past that scale a Bloom
filter or a rolling window index becomes the right optimisation; not
now.

Attribution
-----------

Design: T-tier-c-admission-gate. JSONL single-file discipline from
msg-3648 v1 §4 (Bohr); 6-kind enum from msg-3708 §2 (Bohr); allowlist
restriction from msg-3702 §1 (Bohr accepting Einstein msg-3701
BLOCKING), widened to ``{proposer, implementer}`` by msg-5657 (Bohr
accepting Einstein msg-5656 BLOCKING). The extraction step (read a
message, resolve its author's role, write the rows) belongs to the
conductor. This module owns only the grammar, the allowlist and the row
shape.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .filesystem.file_lock import APPEND_LOCK_WAIT_S, held_lock
from .precedents import (
    CitationStatus,
    PrecedentCitation,
    PrecedentsMarker,
    SnapshotLoader,
    citation_fields,
    marker_fields,
    parse_precedent_citation,
    resolve_citation,
)
from .tier_c_admission_gate import LogEntry, LogKind, RetryLookup
from .value_objects import Role

DECISION_LOG_AUTHOR_ROLES: frozenset[Role] = frozenset({Role.PROPOSER, Role.IMPLEMENTER})
"""The roles whose ``DECIDED:`` / ``DEFERRED:`` lines become audit-log entries (msg-5657).

Defined once here and imported by every reader (the conductor's extraction step and the U4b
acceptance scan), so the two cannot drift apart. The naysayer is excluded because it quotes other
authors' decisions. Authors with no role at all (``pr-gate-relay``, ``conductor-relay``, operator,
the human) are never parsed.
"""

_DECISION_LINE_RE: re.Pattern[str] = re.compile(r"^[ \t]*(?P<kind>DECIDED|DEFERRED):(?P<rest>.*)$")
_FENCE_RE: re.Pattern[str] = re.compile(r"^[ \t]*(```|~~~)")
_DECISION_SEPARATOR = "—"


@dataclass(frozen=True)
class DecisionLine:
    """One well-formed ``DECIDED:`` / ``DEFERRED:`` line, split at its first em dash."""

    kind: LogKind
    what: str
    reason: str
    #: ``PRECEDENT: <id>@v<n>`` at the end of ``reason`` (PR-2). ``reason`` keeps it verbatim, so
    #: the row key — and so the U4b recount — is the same as before PR-2.
    precedent: PrecedentCitation | None = None


@dataclass(frozen=True)
class DecisionLineScan:
    """What :func:`scan_decision_lines` found in one message body.

    ``lines`` holds the well-formed decision lines, in body order. ``malformed`` holds the raw lines
    that had a line-start prefix but no ``<what> — <reason>`` split. Malformed lines are never
    logged; the caller counts them so they are not dropped silently (msg-5655).
    """

    lines: tuple[DecisionLine, ...]
    malformed: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return not self.lines and not self.malformed


def scan_decision_lines(body: str) -> DecisionLineScan:
    """Find the decision lines in ``body`` under the msg-5657 grammar (see the module docstring).

    Pure: no I/O and no role check. The caller checks that the author's role is in
    :data:`DECISION_LOG_AUTHOR_ROLES` before logging anything.
    """
    lines: list[DecisionLine] = []
    malformed: list[str] = []
    in_fence = False
    for raw in body.splitlines():
        if _FENCE_RE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _DECISION_LINE_RE.match(raw)
        if match is None:
            continue
        what, sep, reason = match.group("rest").partition(_DECISION_SEPARATOR)
        what, reason = what.strip(), reason.strip()
        if not sep or not what or not reason:
            malformed.append(raw.strip())
            continue
        lines.append(
            DecisionLine(
                kind=LogKind(match.group("kind")),
                what=what,
                reason=reason,
                precedent=parse_precedent_citation(reason),
            )
        )
    return DecisionLineScan(lines=tuple(lines), malformed=tuple(malformed))


def decision_log_entries(
    scan: DecisionLineScan,
    *,
    author: str,
    author_role: Role,
    now: datetime,
    marker: PrecedentsMarker | None = None,
    load_snapshot: SnapshotLoader | None = None,
) -> tuple[LogEntry, ...]:
    """The ``DECIDED`` / ``DEFERRED`` :class:`LogEntry` rows for the well-formed lines in ``scan``.

    Each row records ``author_role``, so the audit can tell design-time (proposer) decisions apart
    from implementation-time (implementer) ones (msg-5657). Raises :class:`ValueError` for a role
    outside :data:`DECISION_LOG_AUTHOR_ROLES`, so the allowlist is enforced when rows are built and
    not only by the caller.

    Precedents (T-discretion-precedents-inject-into-role-turns PR-2): ``marker`` is the post's own
    ``<!-- precedents: … -->`` line; its state and hashes are copied onto every row
    (:func:`~spirrow_mindwire.precedents.marker_fields`). A line whose reason ends in
    ``PRECEDENT: <id>@v<n>`` also gets the citation columns and ``precedent_status``, matched
    through ``load_snapshot`` against the rows the marker says were injected. A citation that does
    not match is written with ``precedent_unresolved: true`` and its cause, never dropped
    (``tests/test_precedent_citations.py::test_every_unmatched_citation_is_kept_with_its_cause``).
    With neither argument and no citation, a row is exactly what it was before PR-2.
    """
    if author_role not in DECISION_LOG_AUTHOR_ROLES:
        raise ValueError(f"role {author_role.value!r} may not write decision-log entries")
    ts = now.isoformat()
    from_marker = marker_fields(marker)
    entries: list[LogEntry] = []
    for line in scan.lines:
        payload: dict[str, Any] = {
            "ts": ts,
            "author": author,
            "author_role": author_role.value,
            "what": line.what,
            "reason": line.reason,
            **from_marker,
        }
        if line.precedent is not None:
            status = resolve_citation(line.precedent, marker, load_snapshot)
            payload.update(citation_fields(line.precedent))
            payload["precedent_status"] = status.value
            payload["precedent_unresolved"] = status is not CitationStatus.RESOLVED
        entries.append(LogEntry(kind=line.kind, payload=payload))
    return tuple(entries)


def precedent_violation_entries(
    scan: DecisionLineScan,
    *,
    author: str,
    author_role: Role,
    now: datetime,
    marker: PrecedentsMarker | None = None,
) -> tuple[LogEntry, ...]:
    """``PRECEDENT_BY_NAYSAYER`` rows for the naysayer's decision lines that cite a precedent.

    rev.2 Obj-1-4 (Bohr msg-11553): the naysayer uses precedents only to check other roles'
    citations, so a line-start ``DECIDED:`` / ``DEFERRED:`` with ``PRECEDENT:`` in its post is
    recorded as a violation, under its own kind so it is never a ``DECIDED`` row and never a use
    of the precedent. Lines without a citation produce nothing: the naysayer quoting other
    authors' decisions stays unlogged (msg-3702 §1). Raises :class:`ValueError` for any role but
    the naysayer.
    """
    if author_role is not Role.NAYSAYER:
        raise ValueError(f"role {author_role.value!r} is not the naysayer")
    ts = now.isoformat()
    from_marker = marker_fields(marker)
    return tuple(
        LogEntry(
            kind=LogKind.PRECEDENT_BY_NAYSAYER,
            payload={
                "ts": ts,
                "author": author,
                "author_role": author_role.value,
                "decision_kind": line.kind.value,
                "what": line.what,
                "reason": line.reason,
                **from_marker,
                **citation_fields(line.precedent),
            },
        )
        for line in scan.lines
        if line.precedent is not None
    )


def _entry_to_dict(
    entry: LogEntry,
    *,
    thread: str | None,
    msg_id: str | None,
    project: str | None = None,
) -> dict[str, Any]:
    """Materialise a :class:`LogEntry` as the on-disk JSONL row shape.

    The on-disk row carries the ``kind`` string plus the payload dict
    the gate produced, flattened one level so JSONL scanners can index
    on ``kind`` / ``thread`` / ``msg_id`` directly. ``thread`` and
    ``msg_id`` are optional: the admission gate does not have them (it
    is passed a body, not a message envelope), so the transport layer
    that wraps the gate call fills them in. When both are ``None``
    (unit tests, replay probes) they are omitted from the row.
    """
    row: dict[str, Any] = {"kind": entry.kind.value}
    # PR-4 D4-3: the project is part of magickit B-7's usage key; the single-file log is shared
    # by every project's conductor, so a thread id alone does not say which one wrote the row.
    if project is not None:
        row["project"] = project
    if thread is not None:
        row["thread"] = thread
    if msg_id is not None:
        row["msg_id"] = msg_id
    # Payload keys live next to the top-level keys so ``jq '.kind'``
    # and ``jq '.reason'`` both work without a nested prefix. The
    # payload never carries ``kind`` / ``thread`` / ``msg_id`` itself
    # (those live above the payload), so the merge is unambiguous.
    row.update(entry.payload)
    return row


def append_log_entry(
    log_path: Path,
    entry: LogEntry,
    *,
    thread: str | None = None,
    msg_id: str | None = None,
    project: str | None = None,
) -> None:
    """Append a single :class:`LogEntry` to the JSONL log at ``log_path``.

    The write is a single ``open(..., "a")`` + one ``write`` + one
    newline, made while holding the side lock ``<log>.lock``
    (:func:`held_lock`, PR-A0 A0b). Writers in other processes wait for
    that lock, so two appends never interleave into a torn line on
    either platform (pinned by
    ``tests/test_file_lock_appends.py::test_two_processes_appending_keep_every_line_whole``).
    A lock wait past ``APPEND_LOCK_WAIT_S`` raises an ``OSError``.

    Parent directories are created if missing so a fresh install with
    an empty state directory does not fault the first time the gate
    fires. A permission or quota failure on the write is left to
    propagate — the caller must not silently drop admission events.
    """
    row = _entry_to_dict(entry, thread=thread, msg_id=msg_id, project=project)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False, sort_keys=True)
    with held_lock(log_path, APPEND_LOCK_WAIT_S), log_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def append_log_entries(
    log_path: Path,
    entries: Iterable[LogEntry],
    *,
    thread: str | None = None,
    msg_id: str | None = None,
    project: str | None = None,
) -> None:
    """Append several :class:`LogEntry` values in the given order.

    Convenience for the common case where a single admission call
    returns a small list of entries (a legacy admit is one
    ``LABEL_MIGRATION`` row; a RETRY admit on a legacy label is one
    ``LABEL_MIGRATION`` + one ``RETRY_ADMIT``, in that order). The
    RETRY lookup scans the file FORWARDS from oldest to newest row
    and lets the last observation for a given UUID win (see
    :func:`build_retry_lookup`) — so keeping the ``RETRY_ADMIT``
    strictly after the ``LABEL_MIGRATION`` it describes is a
    presentation convention (the log tells a coherent left-to-right
    story of what the gate did), not a correctness requirement.
    """
    for entry in entries:
        append_log_entry(log_path, entry, thread=thread, msg_id=msg_id, project=project)


def iter_rows(log_path: Path) -> Iterator[dict[str, Any]]:
    """Yield each JSONL row in ``log_path``, skipping malformed rows.

    A malformed row is not a fatal condition here — the JSONL file
    could have been touched by an external tool, or a previous writer
    could have raced with a rotation. The gate's correctness never
    depends on a corrupt row being absent, only on the well-formed
    rows being present. So we skip malformed rows silently rather
    than raising, and let a future validator surface them.

    An empty file (or a missing file) yields no rows.
    """
    if not log_path.exists():
        return
    with log_path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def build_retry_lookup(log_path: Path) -> RetryLookup:
    """Return a :data:`~spirrow_mindwire.tier_c_admission_gate.RetryLookup`
    for the log at ``log_path``.

    The returned callable ``(uuid, author) -> bool`` scans the log
    each time it is called. That is deliberately not memoised: the
    admission gate is invoked at most once per message, and the log
    scan is bounded by the number of bounces to date (small). A
    memoised lookup would cache stale answers whenever the RETRY_ADMIT
    a fresh admission wrote is not yet visible to a subsequent call
    in the same process — a category of bug the whole "no shared
    state" design of msg-3648 v1 §4 exists to avoid.

    The rule (msg-3710 §1 "RETRY_ADMIT が append されたら uuid は
    resolved"): a UUID is an unresolved bounce for an author when the
    LAST event in the log against the ``(retry_uuid, author)`` PAIR
    is a ``BOUNCED`` — i.e. no later ``RETRY_ADMIT`` for the SAME
    ``(uuid, author)`` pair has resolved it yet. Because a UUID may
    be reused across independent bounce/admit cycles (e.g. a sequence
    counter, or a hash collision in a short-token space), we cannot
    exit the scan at the first ``RETRY_ADMIT`` we see: a subsequent
    ``BOUNCED`` with the same UUID re-opens the state, and the
    truthful answer is the last observation. So the scan reads the
    whole file forwards, updating a single ``bounced`` flag as it
    goes, and returns whatever the final state was. This is the fix
    for PR-gate objection #322-1 (forward-scan) and #322-4
    (cross-author scoping).

    Author scoping (PR-gate objection #322-4): both the ``BOUNCED``
    open and the ``RETRY_ADMIT`` close must match the target author,
    not only the UUID. ``decide_admission`` stamps every entry with
    the message author it received, so a shared UUID between two
    authors (say Alice's and Bob's colliding sequence-counter values)
    keeps two independent flags. Absent this scoping, Bob's admission
    would clear Alice's unresolved bounce and lock her out of the
    retry path — the exact "trapping the user in an infinite loop"
    class of bug the RETRY prologue exists to prevent.

    Callers that want a different UUID field name should re-derive
    this callable — the field name is a contract between the gate's
    output shape and the log's on-disk format, and both live in the
    same package on purpose so a rename can be caught at type-check
    time.
    """

    def _lookup(uuid: str, author: str) -> bool:
        # Read the whole file forwards; let the last observation for
        # this (uuid, author) pair win. Rows that reference a
        # different UUID or a different author are irrelevant to this
        # author's retry state and are skipped whole.
        bounced = False
        for row in iter_rows(log_path):
            if row.get("retry_uuid") != uuid:
                continue
            if row.get("author") != author:
                continue
            kind = row.get("kind")
            if kind == LogKind.BOUNCED.value:
                bounced = True
            elif kind == LogKind.RETRY_ADMIT.value:
                bounced = False
        return bounced

    return _lookup


DecisionKey = tuple[str, str, str, str]
"""``(msg_id, kind, what, reason)``: what identifies one decision-log row within a thread."""


def decision_key(msg_id: str, entry: LogEntry) -> DecisionKey:
    """The :data:`DecisionKey` of a ``DECIDED`` / ``DEFERRED`` entry built for ``msg_id``."""
    return (
        msg_id,
        entry.kind.value,
        str(entry.payload.get("what", "")),
        str(entry.payload.get("reason", "")),
    )


DECISION_KEY_KINDS: frozenset[LogKind] = frozenset({LogKind.DECIDED, LogKind.DEFERRED})
"""The kinds the U4b recount compares (the default of every key reader below)."""

EXTRACTED_KEY_KINDS: frozenset[LogKind] = DECISION_KEY_KINDS | {LogKind.PRECEDENT_BY_NAYSAYER}
"""Every kind the conductor's extraction writes, so its idempotency check covers all of them."""


def logged_decision_keys(
    log_path: Path, *, thread: str, kinds: frozenset[LogKind] = DECISION_KEY_KINDS
) -> Counter[DecisionKey]:
    """The ``DECIDED`` / ``DEFERRED`` rows already in the log for ``thread``, as a multiset of keys.

    The conductor sees the same message on more than one run (every run re-reads the whole thread),
    so extraction must be idempotent. It is idempotent per *entry*, not per message: a write that
    failed after some of a message's rows reached the file leaves the rest missing, and a
    per-message "any row present" check would then skip them forever (PR #418 gate, finding 2).
    Comparing keys lets the caller write exactly the rows that are missing. A multiset, so that two
    identical lines in one message are two rows. One full scan per call, for the same reason as
    :func:`build_retry_lookup`.
    """
    return logged_decision_keys_by_thread(log_path, threads={thread}, kinds=kinds)[thread]


def logged_decision_keys_by_thread(
    log_path: Path,
    *,
    threads: Iterable[str],
    kinds: frozenset[LogKind] = DECISION_KEY_KINDS,
) -> dict[str, Counter[DecisionKey]]:
    """:func:`logged_decision_keys` for several threads in one pass over the log.

    Every requested thread gets an entry, empty if it has no rows. A caller that compares many
    threads (the U4b acceptance scan) reads the file once instead of once per thread (PR #449
    gate, advisory 2); :func:`logged_decision_keys` delegates here, so both build keys one way.
    """
    return decision_keys_by_thread(iter_rows(log_path), threads=threads, kinds=kinds)


def decision_keys_by_thread(
    rows: Iterable[Mapping[str, Any]],
    *,
    threads: Iterable[str],
    kinds: frozenset[LogKind] = DECISION_KEY_KINDS,
) -> dict[str, Counter[DecisionKey]]:
    """The key-building half of :func:`logged_decision_keys_by_thread`, over rows already read.

    Opens no file: a caller that needs something else from the same pass (the acceptance scan's
    ``DECIDED`` / ``DEFERRED`` / ``BOUNCED`` totals) feeds a pass-through over :func:`iter_rows`
    in, so the log is read exactly once (U4c, Bohr msg-6490 step E).
    """
    kind_values = {k.value for k in kinds}
    by_thread: dict[str, Counter[DecisionKey]] = {t: Counter() for t in threads}
    for row in rows:
        keys = by_thread.get(str(row.get("thread")))
        if keys is None or row.get("kind") not in kind_values:
            continue
        keys[
            (
                str(row.get("msg_id", "")),
                str(row.get("kind")),
                str(row.get("what", "")),
                str(row.get("reason", "")),
            )
        ] += 1
    return by_thread


def missing_decision_entries(
    entries: Iterable[LogEntry], *, msg_id: str, logged: Counter[DecisionKey]
) -> tuple[LogEntry, ...]:
    """The subset of ``entries`` (built for ``msg_id``) that ``logged`` does not already hold.

    Order is kept. ``logged`` is consumed as the entries are matched, so it must be a copy the
    caller can spend, or the caller must want the consumption (several messages share one scan).
    """
    missing: list[LogEntry] = []
    for entry in entries:
        key = decision_key(msg_id, entry)
        if logged[key] > 0:
            logged[key] -= 1
            continue
        missing.append(entry)
    return tuple(missing)
