"""A-2: a declared wait whose condition holds, but whose wake never came.

T-unified-stop-watchdog, design answer A-2 (Takahito, 2026-12-01): a thread that waits with
``BLOCKED-ON: <arm> <ref>`` is not a stop until its 72h ceiling (``blocked_on_expired``). The
park-wake tick (:mod:`spirrow_mindwire.park_wake`) is what ends the wait: when the condition holds
it posts the deferred ``NEXT: <wake>``. When that does not happen -- the project is not swept, the
probe times out every tick, the post keeps failing, the tick is not wired for that project -- the
thread sat silent until the ceiling, although its condition had held for days.

The ledger therefore reads the condition itself, for the arms a program can decide:

=============  ===============================================
arm            holds when
=============  ===============================================
``pr``         that PR is merged or closed
``thread``     that thread is resolved
``deploy``     that deploy request is terminal
=============  ===============================================

``queue-empty`` is not read: it is not monotonic (waking one park falsifies it for the others),
so "it held once" says nothing about a wake that is overdue.

A wait whose condition has held for :data:`UNWOKEN_AFTER` while the thread head is still the
waiting message is a stop (:func:`unwoken_stops`), from that tick on. The park-wake tick runs
every sweep tick (2 minutes), so an hour is thirty missed chances, not a race with it.

**When the condition started to hold.** Read facts carry no time, so the first tick that reads the
condition as held records it (``state/unwoken-waits.json``, one row per waiting thread). The
hour is counted from there. The row is keyed to the waiting head: any later message on the thread
(the wake included) drops it, and the same thread waiting again starts a new row. A fact that
could not be read keeps the row as it is, so one failed read neither opens nor resets a stop.

The ledger reads, never writes: it does not post the wake. Who acts is in the playbook
(``blocked_on_unwoken``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from spirrow_mindwire.github.client import PrRef, PrState
from spirrow_mindwire.park_wake.decide import Fact, Trigger, TriggerArm, parse_trigger
from spirrow_mindwire.park_wake.runner import FactReader
from spirrow_mindwire.stall_ledger.scope import LoopScope

#: A condition that has held this long without a wake is a stop.
UNWOKEN_AFTER = timedelta(hours=1)

#: The arms read here: the monotonic ones (module docstring).
WATCHED_ARMS = frozenset({TriggerArm.PR, TriggerArm.THREAD, TriggerArm.DEPLOY})

STATE_FILE = "unwoken-waits.json"

#: Reads per tick. Beyond it, reading resumes on the next tick where this one stopped (the cursor in
#: the state file), so every condition is read in turn; an unread row is kept as it is.
MAX_READS_PER_TICK = 40

#: The read-only magickit tools the facts need.
FACT_READ_TOOLS = frozenset({"chatroom_get_thread", "deploy_status"})


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


class PrStateSource(Protocol):
    async def fetch_pr_state(self, pr: PrRef) -> PrState: ...


@dataclass(frozen=True)
class Wait:
    """One thread whose head waits on a condition this module reads."""

    unit: str  # thread:<project>/<thread_id>
    project: str
    head: str  # the waiting message's id
    trigger: Trigger
    wake: str  # the NEXT: the wait defers ("" when the head names none)


def waits(
    heads: Mapping[str, Any],
    *,
    scope: LoopScope,
    held: Collection[str] = (),
) -> list[Wait]:
    """The waits in the ledger's head cache that this module watches.

    A held project is skipped: nothing wakes its threads by design, and the hold is a stop of its
    own (``standing.hold_stops``). A project outside the loop's scope is skipped too (no park-wake
    tick runs for it). An empty scope means "every project" (a tick run without ``--sweep-json``).
    """
    projects = set(scope.projects)
    out: list[Wait] = []
    for unit, head in sorted(heads.items()):
        if not str(unit).startswith("thread:") or not isinstance(head, dict):
            continue
        if head.get("detail") != "blocked_on":
            continue
        trigger_text = head.get("trigger")
        msg = head.get("last_msg_id")
        if not isinstance(trigger_text, str) or not isinstance(msg, str) or not msg:
            continue
        key = str(unit).removeprefix("thread:")
        project, _, thread_id = key.partition("/")
        if not project or not thread_id or project in held:
            continue
        if projects and project not in projects:
            continue
        arm, _, operand = trigger_text.strip().partition(" ")
        trigger = parse_trigger(arm, operand.strip(), project=project)
        if trigger is None or trigger.arm not in WATCHED_ARMS:
            continue
        wake = head.get("next_token")
        out.append(Wait(str(unit), project, msg, trigger, wake if isinstance(wake, str) else ""))
    return out


async def read_facts(
    found: list[Wait],
    *,
    mcp: ToolCaller | None,
    gh: PrStateSource | None,
    timeout: timedelta,
    limit: int = MAX_READS_PER_TICK,
    start: int = 0,
) -> tuple[dict[str, tuple[Fact, str]], int]:
    """Each trigger key's fact, read once, and the cursor for the next tick.

    A source not given, or a read that fails, is unknown. At most ``limit`` keys are read, taken
    in turn from position ``start`` of the distinct keys (wrapping round); the cursor returned is
    the position after the last one taken, whatever the reads said, so a cap below the number of
    keys still reads every key within a few ticks (PR #641 gate round 1).
    """
    reader = FactReader(
        mcp=mcp if mcp is not None else _NoMcp(),
        gh=gh if gh is not None else _NoGitHub(),
        roster={},
        project="",
        own_heads=[],
        own_heads_complete=False,
    )
    by_key: dict[str, Wait] = {}
    for wait in found:
        by_key.setdefault(wait.trigger.key, wait)
    keys = list(by_key)
    if not keys:
        return {}, 0
    first = start % len(keys)
    taken = [keys[(first + i) % len(keys)] for i in range(min(limit, len(keys)))]
    facts: dict[str, tuple[Fact, str]] = {}
    for key in taken:
        wait = by_key[key]
        if wait.trigger.arm is TriggerArm.PR and gh is None:
            facts[key] = (Fact.UNKNOWN, "no-github")
            continue
        if wait.trigger.arm is not TriggerArm.PR and mcp is None:
            facts[key] = (Fact.UNKNOWN, "no-magickit")
            continue
        try:
            facts[key] = await asyncio.wait_for(reader.fact(wait.trigger), timeout.total_seconds())
        except Exception as exc:  # one key's failure costs that key only
            facts[key] = (Fact.UNKNOWN, f"read-failed: {type(exc).__name__}")
    return facts, (first + len(taken)) % len(keys)


class _NoMcp:
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        raise RuntimeError("no magickit")


class _NoGitHub:
    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        raise RuntimeError("no github")


def update(
    state: Mapping[str, Any],
    found: list[Wait],
    facts: Mapping[str, tuple[Fact, str]],
    *,
    now: datetime,
) -> dict[str, Any]:
    """The new rows: one per wait whose condition has been read as held (module docstring)."""
    out: dict[str, Any] = {}
    for wait in found:
        old = state.get(wait.unit)
        same = (
            isinstance(old, dict)
            and old.get("head") == wait.head
            and old.get("trigger") == wait.trigger.key
        )
        fact, why = facts.get(wait.trigger.key, (Fact.UNKNOWN, "not-read"))
        if fact is Fact.FIRED:
            held_since = old.get("held_since") if same and isinstance(old, dict) else None
            out[wait.unit] = {
                "head": wait.head,
                "trigger": wait.trigger.key,
                "wake": wait.wake,
                "held_since": held_since or now.isoformat(),
                "fact": why,
                "read_at": now.isoformat(),
            }
        elif fact is Fact.UNKNOWN and same:
            out[wait.unit] = old  # not read: neither opened nor reset
    return out


def _load(state_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((state_dir / STATE_FILE).read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_state(state_dir: Path) -> dict[str, Any]:
    """The rows (``{"rows": {unit: row}, "cursor": n}`` on disk); ``{}`` when unreadable."""
    rows = _load(state_dir).get("rows")
    return rows if isinstance(rows, dict) else {}


def load_cursor(state_dir: Path) -> int:
    """Where the next tick starts reading (:func:`read_facts`); 0 when unreadable."""
    cursor = _load(state_dir).get("cursor")
    return cursor if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0 else 0


def save_state(state_dir: Path, state: Mapping[str, Any], *, cursor: int = 0) -> None:
    path = state_dir / STATE_FILE
    tmp = path.with_suffix(".json.tmp")
    text = json.dumps(
        {"cursor": cursor, "rows": state}, ensure_ascii=True, indent=1, sort_keys=True
    )
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


async def refresh(
    state_dir: Path,
    heads: Mapping[str, Any],
    *,
    scope: LoopScope,
    held: Collection[str],
    mcp: ToolCaller | None,
    gh: PrStateSource | None,
    timeout: timedelta,
    now: datetime,
) -> dict[str, Any]:
    """Read this tick's facts and save the rows. Returns the rows saved."""
    found = waits(heads, scope=scope, held=held)
    facts, cursor = await read_facts(
        found, mcp=mcp, gh=gh, timeout=timeout, start=load_cursor(state_dir)
    )
    rows = update(load_state(state_dir), found, facts, now=now)
    save_state(state_dir, rows, cursor=cursor)
    return rows


__all__ = [
    "FACT_READ_TOOLS",
    "MAX_READS_PER_TICK",
    "STATE_FILE",
    "UNWOKEN_AFTER",
    "WATCHED_ARMS",
    "Wait",
    "load_cursor",
    "load_state",
    "read_facts",
    "refresh",
    "save_state",
    "update",
    "waits",
]
