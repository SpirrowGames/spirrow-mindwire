"""Put the open stops on the Operator board (T-unified-stop-watchdog, Takahito 2026-11-30).

Every tick replaces this host's set on magickit with ``PUT /v1/stops/{host}``. The board shows the
stops and -- because it runs on another machine -- shows a red band when the puts stop arriving:
that is how a whole-host outage of the loop host becomes visible (option (b), Takahito
2026-11-30). ``stale_after_seconds`` is therefore three ticks: one missed tick is not an outage.

The call goes straight to the tailnet host (``MINDWIRE_DECISION_DASHBOARD_URL``), never through
the notification proxy, as the conductor's material PUT does (msg-1445 §6). A put that fails is
returned to the caller, which reports the board as a source it cannot reach -- so a board that
stops receiving is itself noticed on Discord.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from spirrow_mindwire.stall_ledger.chains import Cycle, Folding, Waiter, fold, waiting_suffix
from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import PR_HELD, blind_step

ENV_BASE_URL = "MINDWIRE_DECISION_DASHBOARD_URL"
SCHEMA = 1
#: Three ledger ticks (15 min each): one late tick does not turn the board red.
STALE_AFTER = timedelta(minutes=45)

Putter = Callable[[str, dict[str, Any]], "PutResult"]


@dataclass(frozen=True)
class PutResult:
    ok: bool
    detail: str


def _z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: The fixed words of a bundled hold row; only the PR numbers and the days vary (msg-14051).
HELD_REASON = "設計で決めた hold (`Gate: hold`) により gate を撃たずに止めている PR"


def _held_repo(stop: OpenStop) -> str | None:
    """``owner/repo`` of a ``pr:`` stop whose only cause is an intended hold, else ``None``."""
    kind, _, slug = stop.unit.partition(":")
    if kind != "pr" or stop.causes != (PR_HELD,):
        return None
    repo, sep, number = slug.rpartition("#")
    return repo if sep and repo and number.isdigit() else None


#: The fixed words of a cycle row (PR-B); the ring is listed after them, from its smallest unit.
CYCLE_REASON = "BLOCKED-ON の待ちが循環している"
CYCLE_ACTION = (
    "循環しているスレッドのどれか 1 本で、待ち先を決め直して BLOCKED-ON を外す "
    "(どれも相手を待っているので、このままでは誰も起きない)"
)


def _agreed_who(stops: Sequence[OpenStop]) -> str | None:
    """The mover every stop names, or ``None`` when one is unknown or they differ (msg-15039)."""
    whos = {s.next_who for s in stops}
    if len(whos) == 1 and (who := next(iter(whos))) is not None:
        return who.wire
    return None


def _stop_row(s: OpenStop, waiters: Sequence[Waiter] = ()) -> dict[str, Any]:
    row: dict[str, Any] = {
        "unit": s.unit,
        "since": _z(s.since),
        "next": s.next_token,
        "reason": s.reason + waiting_suffix(waiters),
        "next_action": s.next_action,
    }
    # Optional key (msg-3854): left out when unknown or mixed, so the receiver counts it as
    # undecidable rather than reading a guess.
    # A root row keeps its own mover: the root is where the work is (msg-15061).
    if s.next_who is not None:
        row["next_who"] = s.next_who.wire
    return row


def _cycle_row(cycle: Cycle, waiters: Sequence[Waiter]) -> dict[str, Any]:
    ring = " → ".join(u.partition(":")[2] or u for u in (*cycle.ring, cycle.ring[0]))
    row: dict[str, Any] = {
        "unit": cycle.id,
        "since": _z(_cycle_earliest(cycle).since),
        "next": None,
        "reason": f"{CYCLE_REASON}: {ring}" + waiting_suffix(waiters),
        "next_action": CYCLE_ACTION,
    }
    if (who := _agreed_who(cycle.stops)) is not None:
        row["next_who"] = who
    return row


def _cycle_earliest(cycle: Cycle) -> OpenStop:
    """The cycle's earliest stop, the first in board order on a tie (``min`` keeps the first).

    The cycle row takes this stop's place and its ``since``: one choice for both.
    """
    return min(cycle.stops, key=lambda s: s.since)


def board_rows(
    stops: Sequence[OpenStop],
    *,
    now: datetime,
    heads: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The board's rows: every stop as it is, except intended holds, one row per repo.

    T-stall-ledger-shows-symptoms-not-roots item 2 (Bohr msg-14051, go msg-14116). The per-PR
    stops, their notices and their notice ids are untouched; only this view bundles them into
    ``pr-held:<owner/repo>``, whose ``since`` is the earliest member's and whose reason names each
    PR with its days since it stopped. This is the one place the board's rows are shaped, so a
    later pass (PR-B's chain grouping) goes in front of it here (Obj-1-9). A bundled row sits where
    its earliest member would have (lowest ``since``; on a tie, the first seen), whatever order the
    members come in. Pinned by
    tests/test_stall_ledger_pr_held.py::test_board_bundles_held_prs_per_repo and
    tests/test_stall_ledger_pr_held.py::test_bundle_sits_at_its_earliest_member_out_of_order.

    PR-B (item 1, msg-12957 / msg-15061): with ``heads`` (the tick's ``thread_heads``), a stop
    that is only a wait on another row is not a row of its own: it is named under the row it
    waits on (:mod:`~spirrow_mindwire.stall_ledger.chains`), and a cycle of waits is one
    ``cycle:<smallest unit>`` row placed where its earliest stop would have been. The chains are
    resolved on the per-PR stops first, then the held PRs are bundled, so a wait on #688 sits
    under ``pr-held:<owner/repo>`` (Obj-1-9). Without ``heads`` nothing is folded. Pinned by
    tests/test_stall_ledger_chains.py.
    """
    folding = fold(stops, heads) if heads else Folding()
    cycle_anchor = {cid: _cycle_earliest(c).unit for cid, c in folding.cycles.items()}
    #: Board order of every stop given, so a bundle lists its waiters as the board met them.
    board_order = {s.unit: i for i, s in reversed(list(enumerate(stops)))}
    stops = [s for s in stops if s.unit not in folding.root_of]
    held: dict[str, list[OpenStop]] = {}
    #: Per repo, the index of its earliest member (lowest ``since``; on a tie, the first seen).
    anchor: dict[str, int] = {}
    for index, stop in enumerate(stops):
        repo = _held_repo(stop)
        if repo is None:
            continue
        held.setdefault(repo, []).append(stop)
        if repo not in anchor or stop.since < stops[anchor[repo]].since:
            anchor[repo] = index
    rows: list[dict[str, Any]] = []
    for index, stop in enumerate(stops):
        repo = _held_repo(stop)
        if repo is None:
            cid = folding.cycle_of.get(stop.unit)
            if cid is None:
                rows.append(_stop_row(stop, folding.waiters.get(stop.unit, ())))
            elif cycle_anchor[cid] == stop.unit:
                rows.append(_cycle_row(folding.cycles[cid], folding.waiters.get(cid, ())))
            continue
        if anchor[repo] != index:
            continue
        members = sorted(held[repo], key=lambda s: int(s.unit.rpartition("#")[2]))
        listed = "、".join(
            f"#{m.unit.rpartition('#')[2]} (停止から {max((now - m.since).days, 0)} 日)"
            for m in members
        )
        # Every member's waiters in the board's order (msg-15061), not member-then-waiter order.
        # ``fold`` attaches each waiter once, but two member stops may share a unit, so the
        # waiter lists are read once per distinct member unit and each waiter unit kept once.
        # Pinned by tests/test_stall_ledger_chains.py::test_bundle_waiters_in_board_order,
        # tests/test_stall_ledger_chains.py::test_same_waiter_counts_once_on_the_bundle and
        # tests/test_stall_ledger_chains.py::test_repeated_held_target_counts_its_waiter_once.
        unique: dict[str, Waiter] = {}
        for member_unit in dict.fromkeys(m.unit for m in members):
            for w in folding.waiters.get(member_unit, ()):
                unique.setdefault(w.unit, w)
        waiting = sorted(unique.values(), key=lambda w: board_order[w.unit])
        row: dict[str, Any] = {
            "unit": f"pr-held:{repo}",
            # The anchor is the earliest member, so placement and timestamp share one choice.
            "since": _z(stop.since),
            "next": None,
            "reason": f"{HELD_REASON}: {listed}" + waiting_suffix(waiting),
            # Assumes the ``pr_held`` play step is fixed text, not per PR, so one member's action
            # stands for the repo; a PR-specific step there would need agreement handling here.
            "next_action": members[0].next_action,
        }
        # As ``_stop_row``: carried only when every member names the same mover; unknown or
        # mixed leaves the key out. Pinned by
        # tests/test_stall_ledger_pr_held.py::test_bundle_next_who_only_when_members_agree.
        if (who := _agreed_who(members)) is not None:
            row["next_who"] = who
        rows.append(row)
    return rows


def payload(
    stops: Sequence[OpenStop],
    blind: Mapping[str, tuple[str, datetime]],
    *,
    now: datetime,
    heads: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The body of ``PUT /v1/stops/{host}``. ``heads``: see :func:`board_rows`."""
    return {
        "schema": SCHEMA,
        "generated_at": _z(now),
        "stale_after_seconds": int(STALE_AFTER.total_seconds()),
        "stops": board_rows(stops, now=now, heads=heads),
        "blind": [
            {
                "source": name,
                "outcome": outcome,
                "since": _z(since),
                "next_action": blind_step(name),
            }
            for name, (outcome, since) in sorted(blind.items())
        ],
    }


def url_for(base_url: str, host: str) -> str:
    return f"{base_url.rstrip('/')}/v1/stops/{quote(host, safe='')}"


def http_putter(*, timeout: float = 20.0) -> Putter:
    import httpx

    def put(url: str, body: dict[str, Any]) -> PutResult:
        try:
            # trust_env=False: never through HTTPS_PROXY / the notification proxy.
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.put(url, json=body)
        except httpx.HTTPError as exc:
            return PutResult(False, type(exc).__name__)
        if 200 <= response.status_code < 300:
            return PutResult(True, f"http_{response.status_code}")
        return PutResult(False, f"http_{response.status_code}")

    return put


def push(
    *,
    base_url: str | None,
    host: str,
    stops: Sequence[OpenStop],
    blind: Mapping[str, tuple[str, datetime]],
    now: datetime,
    putter: Putter | None = None,
    heads: Mapping[str, Any] | None = None,
) -> PutResult:
    """One put. ``base_url`` unset is a failure too (the board would never hear from us)."""
    if not base_url or not base_url.strip():
        return PutResult(False, f"{ENV_BASE_URL} unset")
    put = putter if putter is not None else http_putter()
    return put(url_for(base_url, host), payload(stops, blind, now=now, heads=heads))


__all__ = [
    "CYCLE_ACTION",
    "CYCLE_REASON",
    "ENV_BASE_URL",
    "HELD_REASON",
    "PR_HELD",
    "STALE_AFTER",
    "PutResult",
    "board_rows",
    "http_putter",
    "payload",
    "push",
    "url_for",
]
