"""``mindwire secretary-shadow eval``: evaluate R-stop rows and aggregate them (stage S, PR-5b 2b).

Design: Bohr msg-14665 §1-4 as revised by msg-14667 (Einstein round 38 go), within msg-12851 §2
(the one result file is ``secretary_shadow.jsonl``; no Magickit push, no external LLM).

* **Source (msg-14665 §1, msg-14667 Obj-37-4).** Each R-stop row is assigned to D-1 or D-2 from
  the ledgers, never from the row: D-1 when an R-turn ``post_done`` of this thread names the
  origin as its ``msg_id`` and that post belongs to a turn launched with the naysayer role; D-2
  when a ``continue_admitted`` row of the continuation ledger names the origin as its
  ``relay_msg_id``. Exactly one match decides the type; both is ``source_ambiguous``, neither is
  ``source_unknown``, and a ledger that could not be read is ``source_ledger_unreadable`` — also
  when the other ledger matched, since a double match cannot then be ruled out
  (``tests/test_secretary_shadow_aggregate.py::test_unreadable_ledger_is_kept_apart_from_no_match``).
  A ledger with a malformed line, or with a source row whose identifiers have the wrong type,
  is unreadable too (``::test_malformed_source_ledger_line_is_unreadable``,
  ``::test_wrong_typed_source_identifiers_are_unreadable``). A stop whose project, thread or
  origin is missing or empty is ``source_identity_incomplete`` and matches nothing
  (``::test_incomplete_stop_identity_matches_nothing``). The R-turn ledger carries no body hash,
  so the D-1 hash condition of msg-12851 §4 is not read here; the link is the ``msg_id`` the
  conductor itself recorded after posting.
* **Stop reasons (msg-14665 §3).** Only :data:`EVAL_STOP_REASONS` are evaluated; a row with any
  other ``stop_reason`` is kept and counted as ``stop_reason_out_of_scope``
  (``::test_out_of_scope_stop_reason_is_counted_not_evaluated``).
* **Two columns, one count (msg-14667 Obj-37-1).** Every stop is one ``eval`` row and counts once
  in ``stops``. The structural result (``Outcome`` / ``ThreadSide`` / reasons) and the D-1 body
  condition are separate columns; in 2b the body condition is always ``undeterminable`` /
  ``origin_text_unavailable`` because no excerpt is stored (msg-14665 §2)
  (``::test_structure_and_body_columns_count_one_stop_once``).
* **No candidates in stage S (Round 37 design decision, msg-14667 Obj-37-3).** The summary carries
  ``candidate: not_evaluated_stage_s`` and ``precedent`` / ``route_record`` as ``none``; the
  five-match threshold is not evaluated. ``undeterminable`` keeps its own reasons and is never
  folded into ``absent`` / ``present``.
* **No labels (msg-14667 Obj-37-2).** Nothing here writes a ``kind: "label"`` row
  (``::test_eval_writes_no_label_rows``).

Every run appends its ``eval`` rows and one ``summary`` row under one ``run_id``; a later run's
summary supersedes an earlier one. These results feed the stage-S shadow count only and must not
be used by any stage-E decision that enables a write (see :mod:`.evaluate`).
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .evaluate import ROLELESS_AUTHORS, evaluate_stop
from .turn_ledger import RowKind
from .window import PostSource

__all__ = [
    "EVAL_STOP_REASONS",
    "SECRETARY_SHADOW_FILENAME",
    "LedgerInput",
    "aggregate",
    "classify_source",
    "evaluate_rows",
    "run_eval",
]

SECRETARY_SHADOW_FILENAME = "secretary_shadow.jsonl"
#: Stops that halted in front of the implementer for a person's gate (msg-14665 §3): the plain
#: ``NEXT: human`` / guard (i) redirect stop and the Decider's ``go_gate_to_human``. Closed list:
#: every other ``StopReason`` value is out of scope (table in the PR body).
EVAL_STOP_REASONS: frozenset[str] = frozenset({"human", "go_gate_to_human"})
NAYSAYER_ROLE = "naysayer"
BODY_REASON_D1 = "origin_text_unavailable"


@dataclass(frozen=True)
class LedgerInput:
    """One ledger's rows, or ``None`` when it could not be read."""

    rows: list[dict[str, Any]] | None


class _MalformedEvidenceError(Exception):
    """A source-ledger row carries an identifier of the wrong type.

    The index is built once per run over every project and thread, so raising this
    makes the whole ledger unreadable for every stop of the run, not only stops in
    the malformed row's thread (PR #778 gate round 2, advisory 2). Pinned by
    ``tests/test_secretary_shadow_aggregate.py::test_wrong_typed_source_identifiers_are_unreadable``
    and ``::test_wrong_typed_relay_msg_id_makes_d2_unreadable``, each of which runs a
    second stop of another thread that is ``source_unknown`` on clean ledgers and
    ``source_ledger_unreadable`` once the malformed row is present (gate round 3).
    """


def _ident(v: Any) -> bool:
    """A usable identifier: a nonempty string (PR #778 gate round 1, finding 2)."""
    return isinstance(v, str) and v != ""


def _scalar(v: Any) -> bool:
    """A hashable ledger key component: a string or an int that is not a bool."""
    return isinstance(v, str) or (isinstance(v, int) and not isinstance(v, bool))


def _wrong_type(v: Any) -> bool:
    """Present but not usable as a key: a hash of it could raise, or match by accident."""
    return v is not None and not _scalar(v)


@dataclass(frozen=True)
class _SourceIndex:
    """D-1 / D-2 lookup sets built once per run (gate round 1, finding 5)."""

    d1_origins: frozenset[tuple[str, str, str]] | None
    d2_origins: frozenset[tuple[str, str, str]] | None


def _d1_origins(turn_rows: list[dict[str, Any]]) -> frozenset[tuple[str, str, str]]:
    """``(project, thread, msg_id)`` of every ``post_done`` posted by a naysayer-launched turn.

    Raises :class:`_MalformedEvidenceError` when a key the lookup hashes has the wrong type.
    """
    naysayer_turns: set[tuple[Any, Any, Any]] = set()
    begins: dict[tuple[Any, Any, Any, Any], Any] = {}
    for r in turn_rows:
        kind = r.get("kind")
        if kind == RowKind.LAUNCH_ATTEMPT and r.get("role") == NAYSAYER_ROLE:
            lkey = (r.get("project"), r.get("thread"), r.get("turn_id"))
            if any(_wrong_type(k) for k in lkey):
                raise _MalformedEvidenceError("launch_attempt")
            if all(_ident(k) for k in lkey):
                naysayer_turns.add(lkey)
        elif kind == RowKind.POST_BEGIN:
            key = (r.get("project"), r.get("thread"), r.get("epoch"), r.get("seq"))
            tid = r.get("turn_id")
            if any(_wrong_type(k) for k in (*key, tid)):
                raise _MalformedEvidenceError("post_begin")
            if all(k is not None for k in key):
                begins[key] = tid
    out: set[tuple[str, str, str]] = set()
    for r in turn_rows:
        if r.get("kind") != RowKind.POST_DONE:
            continue
        project, thread, msg_id = r.get("project"), r.get("thread"), r.get("msg_id")
        attempt = r.get("post_attempt_id")
        if any(_wrong_type(k) for k in (project, thread, msg_id)):
            raise _MalformedEvidenceError("post_done")
        if not (_ident(project) and _ident(thread) and _ident(msg_id)):
            continue
        if not isinstance(attempt, list) or len(attempt) != 2:
            continue
        if not (_scalar(attempt[0]) and _scalar(attempt[1])):
            raise _MalformedEvidenceError("post_attempt_id")
        tid = begins.get((project, thread, attempt[0], attempt[1]))
        if tid is not None and (project, thread, tid) in naysayer_turns:
            out.add((str(project), str(thread), str(msg_id)))
    return frozenset(out)


def _d2_origins(cont_rows: list[dict[str, Any]]) -> frozenset[tuple[str, str, str]]:
    """``(project, thread, relay_msg_id)`` of every ``continue_admitted`` row.

    Raises :class:`_MalformedEvidenceError` when an identity component has the wrong
    type, symmetric with :func:`_d1_origins` (PR #778 gate round 2, finding 1). A null
    or missing component stays absent evidence and is skipped.
    """
    out: set[tuple[str, str, str]] = set()
    for r in cont_rows:
        if r.get("kind") != "continue_admitted":
            continue
        project, thread, relay = r.get("project"), r.get("thread"), r.get("relay_msg_id")
        if any(_wrong_type(k) for k in (project, thread, relay)):
            raise _MalformedEvidenceError("continue_admitted")
        if _ident(project) and _ident(thread) and _ident(relay):
            out.add((str(project), str(thread), str(relay)))
    return frozenset(out)


def _index(turn: LedgerInput, cont: LedgerInput) -> _SourceIndex:
    """Malformed source evidence makes that ledger unreadable (gate round 1, finding 3)."""
    d1: frozenset[tuple[str, str, str]] | None = None
    if turn.rows is not None:
        try:
            d1 = _d1_origins(turn.rows)
        except _MalformedEvidenceError:
            d1 = None
    d2: frozenset[tuple[str, str, str]] | None = None
    if cont.rows is not None:
        try:
            d2 = _d2_origins(cont.rows)
        except _MalformedEvidenceError:
            d2 = None
    return _SourceIndex(d1, d2)


def classify_source(
    stop: dict[str, Any], turn: LedgerInput, cont: LedgerInput
) -> tuple[PostSource | None, str]:
    """``(source, reason)``; ``source`` is ``None`` when the type cannot be assigned."""
    return _classify(stop, _index(turn, cont))


def _classify(stop: dict[str, Any], idx: _SourceIndex) -> tuple[PostSource | None, str]:
    key = (stop.get("project"), stop.get("thread"), stop.get("origin_msg_id"))
    if not all(_ident(k) for k in key):
        # Gate round 1, finding 2: a missing or null identifier must not match a missing one.
        return None, "source_identity_incomplete"
    if idx.d1_origins is None or idx.d2_origins is None:
        return None, "source_ledger_unreadable"
    d1, d2 = key in idx.d1_origins, key in idx.d2_origins
    if d1 and d2:
        return None, "source_ambiguous"
    if d1:
        return PostSource.TURN_OUTPUT, "d1"
    if d2:
        return PostSource.RELAY, "d2"
    return None, "source_unknown"


def _stop_key(stop: dict[str, Any]) -> dict[str, Any]:
    return {
        "project": stop.get("project"),
        "thread": stop.get("thread"),
        "origin_msg_id": stop.get("origin_msg_id"),
        "stop_msg_id": stop.get("stop_msg_id"),
        "observed_at": stop.get("observed_at"),
    }


def _undet_col(reason: str) -> dict[str, Any]:
    return {"outcome": "undeterminable", "reason": reason}


def evaluate_rows(
    stops: Iterable[dict[str, Any]], turn: LedgerInput, cont: LedgerInput, *, run_id: str
) -> list[dict[str, Any]]:
    """One ``eval`` row per R-stop row, in input order."""
    out: list[dict[str, Any]] = []
    idx = _index(turn, cont)
    for stop in stops:
        row: dict[str, Any] = {"kind": "eval", "run_id": run_id, "stop": _stop_key(stop)}
        reason = stop.get("stop_reason")
        if not isinstance(reason, str) or reason not in EVAL_STOP_REASONS:
            row.update(
                type=None,
                source_reason="stop_reason_out_of_scope",
                structure=None,
                body=None,
            )
            out.append(row)
            continue
        source, source_reason = _classify(stop, idx)
        if source is None:
            row.update(
                type=None,
                source_reason=source_reason,
                structure=_undet_col(source_reason),
                body=None,
            )
            out.append(row)
            continue
        verdict = evaluate_stop(
            stop,
            turn.rows or [],
            source=source,
            roleless_authors=ROLELESS_AUTHORS,
        )
        row.update(
            type="D-1" if source is PostSource.TURN_OUTPUT else "D-2",
            source_reason=source_reason,
            structure={
                "outcome": str(verdict.outcome),
                "reason": verdict.reason,
                "window": verdict.window,
                "thread": verdict.thread,
                "thread_reason": verdict.thread_reason,
            },
            # msg-14665 §2: the D-1 body condition needs the origin's text, which is not stored.
            body=_undet_col(BODY_REASON_D1) if source is PostSource.TURN_OUTPUT else None,
        )
        out.append(row)
    return out


def aggregate(eval_rows: list[dict[str, Any]], *, run_id: str, malformed: int) -> dict[str, Any]:
    """The ``summary`` row: counts per column, ``stops`` counting each stop once."""

    def count(key: Callable[[dict[str, Any]], Any]) -> dict[str, int]:
        c: Counter[str] = Counter()
        for r in eval_rows:
            k = key(r)
            if k is not None:
                c[str(k)] += 1
        return dict(sorted(c.items()))

    return {
        "kind": "summary",
        "run_id": run_id,
        "stops": len(eval_rows),
        "malformed_stop_lines": malformed,
        "by_source_reason": count(lambda r: r.get("source_reason")),
        "structure_by_outcome_reason": col_count(eval_rows, "structure", "reason"),
        "structure_by_thread_side": count(
            lambda r: (
                f"{r.get('type')}|{r['structure'].get('thread')}|"
                f"{r['structure'].get('thread_reason')}"
                if isinstance(r.get("structure"), dict) and r.get("type") is not None
                else None
            )
        ),
        "body_by_outcome_reason": col_count(eval_rows, "body", "reason"),
        "precedent": "none",
        "route_record": "none",
        "candidate": "not_evaluated_stage_s",
    }


def col_count(rows: list[dict[str, Any]], name: str, field: str) -> dict[str, int]:
    c: Counter[str] = Counter()
    for r in rows:
        v = r.get(name)
        if isinstance(v, dict):
            c[f"{r.get('type')}|{v.get('outcome')}|{v.get(field)}"] += 1
    return dict(sorted(c.items()))


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Rows that are JSON objects, and the count of lines that were not. Missing file → empty."""
    rows: list[dict[str, Any]] = []
    bad = 0
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return rows, 0
    for raw in data.split(b"\n"):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except ValueError:
            bad += 1
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            bad += 1
    return rows, bad


def _read_ledger(path: Path) -> LedgerInput:
    try:
        rows, bad = _read_jsonl(path)
    except OSError:
        return LedgerInput(None)
    # Gate round 1, finding 1: a malformed line may hide the evidence that rules a match out.
    return LedgerInput(None if bad else rows)


def run_eval(state_dir: Path, *, run_id: str | None = None) -> dict[str, Any]:
    """Read R-stop, R-turn and the continuation ledger under ``state_dir``; append the results.

    Returns the summary row. Writes only ``secretary_shadow.jsonl`` in ``state_dir``.
    """
    from ..config import CONTINUATION_LEDGER_FILENAME
    from .stop_ledger import STOP_LEDGER_FILENAME
    from .turn_ledger import TURN_LEDGER_FILENAME

    rid = run_id or uuid.uuid4().hex
    stops, malformed = _read_jsonl(state_dir / STOP_LEDGER_FILENAME)
    stops = [s for s in stops if s.get("kind") == "stop"]
    turn = _read_ledger(state_dir / TURN_LEDGER_FILENAME)
    cont = _read_ledger(state_dir / CONTINUATION_LEDGER_FILENAME)
    rows = evaluate_rows(stops, turn, cont, run_id=rid)
    summary = aggregate(rows, run_id=rid, malformed=malformed)
    with (state_dir / SECRETARY_SHADOW_FILENAME).open("a", encoding="utf-8") as fh:
        for r in [*rows, summary]:
            fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    return summary
