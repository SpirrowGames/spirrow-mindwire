# ruff: noqa: RUF001, RUF002 -- the board text is Japanese, full-width brackets and colon by design (msg-15061).
"""Fold a BLOCKED-ON wait under the stop it is waiting on -- for the board only.

T-stall-ledger-shows-symptoms-not-roots item 1 (PR-B; design v3 Bohr msg-12957, go msg-12958,
develop additions msg-15061, go msg-15062). The board showed every expired wait as its own row,
so one stuck root showed up as many rows 72h later. This module works out, for each stop, which
row it belongs under. It changes no stop, no notice and no notice id: the notices are still one
per stop (Obj-1-6 cut); only :func:`~spirrow_mindwire.stall_ledger.board.board_rows` uses it.

**Reading a wait.** A thread's wait is its cached head (``thread_heads``): a ``blocked_on`` head
whose trigger :func:`~spirrow_mindwire.park_wake.decide.parse_trigger` reads, with the waiting
thread's own project as the default (so the short ``thread T-foo`` resolves). Only the ``thread``
and ``pr`` arms are followed; ``deploy`` and ``queue-empty`` name nothing on the board. A PR has
no head, so a PR is always the end of a walk. A head that is not in the cache is no wait.

**The walk** (msg-12957 PR-B). From a stop A, at each vertex V, in this order:

1. V has an open stop whose causes are not only ``blocked_on_expired``: V is the root.
2. Else, V's head is a wait this module can read: go on to its target, whether V has a stop or not.
3. Else: the root is the deepest vertex on the path, A excluded, that has an open stop; with none,
   A is not folded.

A vertex with no stop is never a row and never counted; it is only named on the way
("A（B 経由）"). The depth is not capped: a visited set ends the walk.

**A cycle.** When the walk comes back to a vertex already on the path, the part that goes round is
the cycle. It is written from its smallest unit, keeping its direction, so every starting point
gives the same id ``cycle:<smallest unit>``. It is a row only when at least one vertex in it has
an open stop; its ``since`` is the earliest of those stops' -- a vertex with no stop is never given
a start time. A wait that runs into a cycle with no open stop is not folded (Einstein msg-15062
advisory 1: it stays on the board as itself).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from spirrow_mindwire.park_wake.decide import ThreadTarget, TriggerArm, parse_trigger
from spirrow_mindwire.stall_ledger.notify import OpenStop

#: The one cause that means "this stop is only a wait that ran out" (playbook key).
WAIT_EXPIRED = "blocked_on_expired"
CYCLE_PREFIX = "cycle:"


@dataclass(frozen=True)
class Waiter:
    """A stop folded under a row, and every vertex it waited through to get there.

    ``via`` holds each intermediate vertex between the stop and its row, whether or not that
    vertex has an open stop of its own (an expired wait passed through is listed too; pinned by
    tests/test_stall_ledger_chains.py::test_wait_on_a_quarantine_unit).
    """

    unit: str
    via: tuple[str, ...] = ()


@dataclass(frozen=True)
class Cycle:
    """A wait cycle with at least one open stop in it."""

    id: str
    #: The vertices in wait order, starting from the smallest unit.
    ring: tuple[str, ...]
    #: The cycle's open stops, in the order the board was given them.
    stops: tuple[OpenStop, ...]


@dataclass
class Folding:
    """What the board does with each stop.

    ``root_of`` maps a folded stop's unit to the row key it sits under: a stop's unit, or a
    :attr:`Cycle.id`. ``waiters`` is that relation from the other side, in the board's order.
    ``cycle_of`` maps each open stop inside a cycle to its cycle's id.
    """

    root_of: dict[str, str] = field(default_factory=dict)
    waiters: dict[str, list[Waiter]] = field(default_factory=dict)
    cycles: dict[str, Cycle] = field(default_factory=dict)
    cycle_of: dict[str, str] = field(default_factory=dict)


def _is_root_stop(stop: OpenStop) -> bool:
    return set(stop.causes) != {WAIT_EXPIRED}


def wait_target(unit: str, heads: Mapping[str, Any]) -> str | None:
    """The unit key ``unit``'s head is waiting on, or ``None`` when it is no readable wait."""
    kind, _, ident = unit.partition(":")
    if kind != "thread":
        return None
    head = heads.get(unit)
    if not isinstance(head, dict) or head.get("detail") != "blocked_on":
        return None
    trigger = head.get("trigger")
    if not isinstance(trigger, str):
        return None
    arm, _, ref = trigger.strip().partition(" ")
    project = ident.partition("/")[0]
    parsed = parse_trigger(arm, ref.strip(), project=project)
    if parsed is None:
        return None
    if parsed.arm is TriggerArm.THREAD and isinstance(parsed.target, ThreadTarget):
        return f"thread:{parsed.target.project}/{parsed.target.thread_id}"
    if parsed.arm is TriggerArm.PR:
        return f"pr:{parsed.ref}"
    return None


def _ring(members: Sequence[str]) -> tuple[str, ...]:
    start = members.index(min(members))
    return tuple(members[start:]) + tuple(members[:start])


def fold(stops: Sequence[OpenStop], heads: Mapping[str, Any]) -> Folding:
    """Work out where every stop sits on the board. Pure; ``stops`` keeps its order.

    Pinned by tests/test_stall_ledger_chains.py (the five-row table of msg-12958 and the
    acceptance cases of msg-15061). Each unit is attached under at most one row: a start that
    is already placed is skipped, so a duplicate stop of one unit adds no second waiter (pinned by
    tests/test_stall_ledger_chains.py::test_same_waiter_counts_once_on_the_bundle).

    Cost: every start walks its own suffix, so an N-stop linear chain takes O(N^2) steps and the
    ``via`` tuples hold O(N^2) references in total, although a row names at most
    :data:`MAX_NAMED` waiters. No size or latency limit is known to be exceeded; the walk is left
    uncapped for correctness (PR #784 round-1 advisory 5).
    """
    by_unit: dict[str, OpenStop] = {}
    for stop in stops:
        by_unit.setdefault(stop.unit, stop)
    out = Folding()
    for stop in stops:
        start = stop.unit
        if start in out.root_of or start in out.cycle_of:
            continue
        path = [start]
        seen = {start: 0}
        root: str | None = None
        cycle: tuple[str, ...] | None = None
        entry = 0
        while True:
            vertex = path[-1]
            here = by_unit.get(vertex)
            if here is not None and _is_root_stop(here):
                root = vertex
                break
            nxt = wait_target(vertex, heads)
            if nxt is None:
                root = next((v for v in reversed(path[1:]) if v in by_unit), None)
                break
            if nxt in seen:
                entry = seen[nxt]
                cycle = _ring(path[entry:])
                break
            seen[nxt] = len(path)
            path.append(nxt)
        if cycle is not None:
            open_in_cycle = tuple(by_unit[v] for v in _board_order(cycle, stops) if v in by_unit)
            if not open_in_cycle:
                continue  # advisory 1: nothing to sit under, so the wait stays as itself
            cid = f"{CYCLE_PREFIX}{cycle[0]}"
            if cid not in out.cycles:
                out.cycles[cid] = Cycle(cid, cycle, open_in_cycle)
                for member in open_in_cycle:
                    out.cycle_of[member.unit] = cid
            if entry > 0:  # a wait running into the cycle from outside sits under it
                _attach(out, start, cid, tuple(path[1:entry]))
            continue
        if root is None or root == start:
            continue
        _attach(out, start, root, tuple(path[1 : path.index(root)]))
    return out


def _board_order(units: Sequence[str], stops: Sequence[OpenStop]) -> list[str]:
    wanted = set(units)
    order = [s.unit for s in stops if s.unit in wanted]
    return list(dict.fromkeys(order))


def _attach(out: Folding, unit: str, root: str, via: tuple[str, ...]) -> None:
    out.root_of[unit] = root
    out.waiters.setdefault(root, []).append(Waiter(unit, via))


#: Names listed on a row before "ほか" (msg-15061).
MAX_NAMED = 5


def _name(unit: str) -> str:
    return unit.partition(":")[2] or unit


def waiting_suffix(waiters: Sequence[Waiter]) -> str:
    """``／これを待っている N 本：a, b（c 経由）, ... ほか``, built from the units, not reasons."""
    if not waiters:
        return ""
    named = []
    for w in waiters[:MAX_NAMED]:
        via = f"（{'、'.join(_name(v) for v in w.via)} 経由）" if w.via else ""
        named.append(f"{_name(w.unit)}{via}")
    more = " ほか" if len(waiters) > MAX_NAMED else ""
    return f"／これを待っている {len(waiters)} 本：{', '.join(named)}{more}"


__all__ = [
    "CYCLE_PREFIX",
    "MAX_NAMED",
    "WAIT_EXPIRED",
    "Cycle",
    "Folding",
    "Waiter",
    "fold",
    "wait_target",
    "waiting_suffix",
]
