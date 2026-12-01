"""SessionBoard under two overlapping claims for one project, thread and identity.

PR #637 gate round 1: the module's central guarantee — "two lanes that both declare before they
compare cannot both miss each other" — is exercised here with two real ``SessionBoard.claim``
coroutines, distinct uuids and tokens, and one shared board fake. A scheduler holds every MCP
call until the test releases it, so each interleaving is deterministic.

Visibility assumption required of ``session_list`` (modelled by :class:`SharedBoard`):

    Every board write (a start or an end) is one entry in a single commit order. A list answer
    is the board state after some PREFIX of that order — it may lag (stale), but it never shows
    a later write while hiding an earlier one.

Under that assumption a claimant whose own start is in its list also sees every start that
committed before it, so the second committer always sees the first; a lagging list that misses
the claimant's own row is ``STALE_READ``. ``test_non_prefix_read_breaks_the_guarantee`` shows
the assumption is load-bearing: a read that hides an earlier row but shows a later one lets both
claims clear.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from spirrow_mindwire.conductor.session_board import (
    END_REASON_DUPLICATE,
    TOOL_DECLARE,
    TOOL_LIST,
    ClaimVerdict,
    SessionBoard,
    SessionClaim,
)

UUID = {"A": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "B": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}
TOKEN = {"A": "token-a", "B": "token-b"}
THREAD = "T-1"
IDENTITY = "Heisenberg"


@dataclass
class _Row:
    cc_session_uuid: str
    thread_id: str
    identity: str
    token: str
    ended_at: str | None = None


#: Chooses how many trailing log entries a list answer hides: (client, log length) -> lag.
LagPolicy = Callable[[str, int], int]


class SharedBoard:
    """A Conclair agent-session board shared by both claimants.

    Writes append to ``log`` (the commit order). ``session_list`` answers from a prefix of
    ``log`` chosen by ``lag`` (0 = up to date). End is accepted only with the row's own token.
    """

    def __init__(self, lag: LagPolicy | None = None) -> None:
        self.log: list[tuple[str, str, str]] = []  # (kind, cc_session_uuid, token)
        self.end_calls: list[tuple[str, dict[str, Any]]] = []
        self._lag = lag or (lambda _c, _n: 0)

    def _rows(self, upto: int) -> dict[str, _Row]:
        rows: dict[str, _Row] = {}
        for i, (kind, cc_uuid, token) in enumerate(self.log[:upto]):
            if kind == "start":
                rows.setdefault(cc_uuid, _Row(cc_uuid, THREAD, IDENTITY, token))
            else:
                rows[cc_uuid].ended_at = f"end#{i}"
        return rows

    def apply(self, client: str, name: str, args: dict[str, Any]) -> Any:
        rows = self._rows(len(self.log))
        if name == TOOL_DECLARE and args["kind"] == "start":
            if args["cc_session_uuid"] not in rows:  # same uuid again: idempotent (T45 rule 5)
                self.log.append(("start", args["cc_session_uuid"], args["mindwire_session_id"]))
            return {"status": "declared"}
        if name == TOOL_DECLARE and args["kind"] == "end":
            self.end_calls.append((client, dict(args)))
            row = rows.get(args["cc_session_uuid"])
            if row is None or row.token != args["mindwire_session_id"] or row.ended_at:
                return {"status": "conflict"}
            self.log.append(("end", row.cc_session_uuid, row.token))
            return {"status": "declared"}
        if name == TOOL_LIST:
            upto = max(0, len(self.log) - self._lag(client, len(self.log)))
            return self._listed(self._rows(upto).values())
        raise AssertionError(f"unexpected call {name} {args}")

    @staticmethod
    def _listed(rows: Any) -> dict[str, Any]:
        items = [
            {
                "cc_session_uuid": r.cc_session_uuid,
                "thread_id": r.thread_id,
                "identity": r.identity,
                "ended_at": r.ended_at,
                "source": "loop",
            }
            for r in rows
        ]
        return {"status": "listed", "items": list(reversed(items))}


class _Gate:
    """One client's view of the board: every call waits until the scheduler releases it."""

    def __init__(self, sched: Scheduler, client: str) -> None:
        self._sched = sched
        self._client = client

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._sched.pending[self._client] = (name, dict(arguments), fut)
        return await fut


class Scheduler:
    """Runs two claims; ``schedule`` names which client's pending call executes next."""

    def __init__(self, board: SharedBoard) -> None:
        self.board = board
        self.pending: dict[str, tuple[str, dict[str, Any], asyncio.Future[Any]]] = {}
        self.trace: list[tuple[str, str, str]] = []

    async def _settle(self, tasks: dict[str, asyncio.Task[SessionClaim]]) -> None:
        for _ in range(1000):
            if all(c in self.pending or t.done() for c, t in tasks.items()):
                return
            await asyncio.sleep(0)
        raise AssertionError("a claimant neither called the board nor finished")

    async def run(self, schedule: list[str]) -> dict[str, SessionClaim]:
        tasks = {
            c: asyncio.ensure_future(
                SessionBoard(
                    _Gate(self, c),
                    project="proj",
                    uuid_factory=functools.partial(UUID.__getitem__, c),
                    token_factory=functools.partial(TOKEN.__getitem__, c),
                ).claim(THREAD, IDENTITY)
            )
            for c in ("A", "B")
        }
        steps = iter(schedule)
        while True:
            await self._settle(tasks)
            if not self.pending:
                break
            want = next(steps, None)
            client = want if want in self.pending else next(iter(sorted(self.pending)))
            name, args, fut = self.pending.pop(client)
            self.trace.append((client, name, args.get("kind", "")))
            fut.set_result(self.board.apply(client, name, args))
        return {c: t.result() for c, t in tasks.items()}


def _run(
    schedule: list[str], lag: LagPolicy | None = None
) -> tuple[dict[str, SessionClaim], SharedBoard, Scheduler]:
    board = SharedBoard(lag)
    sched = Scheduler(board)
    claims = asyncio.run(sched.run(schedule))
    return claims, board, sched


def _assert_invariants(claims: dict[str, SessionClaim], board: SharedBoard) -> None:
    cleared = [c for c, claim in claims.items() if claim.verdict is ClaimVerdict.CLEAR]
    assert len(cleared) <= 1, f"both claims cleared: {claims}"
    for client, args in board.end_calls:
        # A refused claimant ends only its own row, with its own token, as duplicate_detected.
        assert claims[client].verdict is not ClaimVerdict.CLEAR
        assert args["cc_session_uuid"] == UUID[client]
        assert args["mindwire_session_id"] == TOKEN[client]
        assert args["end_reason"] == END_REASON_DUPLICATE
    ended_by = {c for c, _ in board.end_calls}
    for client, claim in claims.items():
        assert (client in ended_by) == (not claim.may_spawn)
    # The cleared row (if any) is still open on the board: nobody ended it.
    final = board._rows(len(board.log))
    for client in cleared:
        assert final[UUID[client]].ended_at is None


def test_both_starts_commit_before_either_compares() -> None:
    claims, board, sched = _run(["A", "B", "A", "B"])
    assert [t[:2] for t in sched.trace[:4]] == [
        ("A", TOOL_DECLARE),
        ("B", TOOL_DECLARE),
        ("A", TOOL_LIST),
        ("B", TOOL_LIST),
    ]
    # Each sees the other's un-ended row: both refuse (the safe side), neither spawns.
    assert claims["A"].verdict is ClaimVerdict.DUPLICATE
    assert claims["A"].holders == (UUID["B"],)
    assert claims["B"].verdict is ClaimVerdict.DUPLICATE
    assert claims["B"].holders == (UUID["A"],)
    _assert_invariants(claims, board)


def test_first_claim_clears_before_second_start_commits() -> None:
    claims, board, _ = _run(["A", "A", "B", "B"])
    assert claims["A"].verdict is ClaimVerdict.CLEAR
    assert claims["B"].verdict is ClaimVerdict.DUPLICATE
    assert claims["B"].holders == (UUID["A"],)
    _assert_invariants(claims, board)


def test_refused_claimant_ends_its_row_while_other_is_still_comparing() -> None:
    # A and B commit; A lists (sees B) and ends its own row; only then does B list.
    claims, board, sched = _run(["A", "B", "A", "A", "B"])
    assert [t for t in sched.trace if t[0] == "A"][-1] == ("A", TOOL_DECLARE, "end")
    assert claims["A"].verdict is ClaimVerdict.DUPLICATE
    # B sees A's row already ended, so B alone clears — still at most one.
    assert claims["B"].verdict is ClaimVerdict.CLEAR
    _assert_invariants(claims, board)


def _schedules() -> list[list[str]]:
    # Each claim makes at most three calls (start, list, end): six choices cover every order.
    return [list(s) for s in itertools.product("AB", repeat=6)]


def test_every_interleaving_up_to_date_reads_at_most_one_clears() -> None:
    outcomes = set()
    for schedule in _schedules():
        claims, board, _ = _run(schedule)
        _assert_invariants(claims, board)
        outcomes.add(tuple(claims[c].verdict for c in "AB"))
    # The enumeration reached every shape: one clears either way, and both refuse.
    assert (ClaimVerdict.CLEAR, ClaimVerdict.DUPLICATE) in outcomes
    assert (ClaimVerdict.DUPLICATE, ClaimVerdict.CLEAR) in outcomes
    assert (ClaimVerdict.DUPLICATE, ClaimVerdict.DUPLICATE) in outcomes


@pytest.mark.parametrize("lag_a,lag_b", list(itertools.product(range(4), repeat=2)))
def test_every_interleaving_prefix_lagging_reads_at_most_one_clears(lag_a: int, lag_b: int) -> None:
    lags = {"A": lag_a, "B": lag_b}
    for schedule in _schedules():
        claims, board, _ = _run(schedule, lambda c, _n: lags[c])
        _assert_invariants(claims, board)
        for claim in claims.values():
            # A lag that hides one's own start is caught as stale, never as clear.
            assert claim.verdict in {
                ClaimVerdict.CLEAR,
                ClaimVerdict.DUPLICATE,
                ClaimVerdict.STALE_READ,
            }


def test_non_prefix_read_breaks_the_guarantee() -> None:
    """The prefix assumption is load-bearing: this fake violates it on purpose."""

    class HidingBoard(SharedBoard):
        def apply(self, client: str, name: str, args: dict[str, Any]) -> Any:
            if name == TOOL_LIST:
                # Shows only the caller's own row, hiding the other's earlier commit.
                rows = self._rows(len(self.log))
                return self._listed([r for r in rows.values() if r.token == TOKEN[client]])
            return super().apply(client, name, args)

    sched = Scheduler(HidingBoard())
    claims = asyncio.run(sched.run(["A", "B", "A", "B"]))
    assert claims["A"].verdict is ClaimVerdict.CLEAR
    assert claims["B"].verdict is ClaimVerdict.CLEAR
