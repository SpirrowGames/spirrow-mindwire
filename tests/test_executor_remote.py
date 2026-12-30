"""The Conductor's remote-turn state machine (ADR-2026-10-09-23 unit 4c, design v3-v6).

Fakes stand in for Magickit's turn requests (#158) and the idempotent post (#175); each fake
keeps its contract (idempotent create, tombstone withdraw, ``status`` with ``pending`` /
``acked``, idempotent ``ack``, one post per ``(thread, key)`` answered without a body on a
replay). A "restart" is a new :class:`RemoteTurnDriver` on the same state directory: nothing in
memory carries over.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.handoff import parse_next_token
from spirrow_mindwire.executor_pool.remote import (
    Idle,
    InflightRemote,
    InflightStore,
    Pending,
    PostAnswer,
    Posted,
    RemotePark,
    RemoteTurnDriver,
    RequestRow,
    Reselect,
    TurnRequestConflictError,
    TurnRequestUnreachableError,
    WithdrawOutcome,
    compose_remote_post,
    idempotency_key,
)
from spirrow_mindwire.magickit.client import ThreadResolvedError

PROJECT = "spirrow-playproof"
THREAD = "T-canary"
EXECUTOR = "sg-proof-dev-01"
BODY = "Did the work.\n\nNEXT: Bohr"


class _Crash(BaseException):
    """The Conductor process dies here (not an ``Exception``: nothing in the driver catches it)."""


@dataclass
class _Row:
    state: str  # queued / claimed / done / rejected / withdrawn / lost
    origin: str = "create"
    result: dict[str, Any] | None = None
    acked: bool = False
    reject_reason: str | None = None

    def status(self) -> str:
        if self.state == "done":
            return "acked" if self.acked else "completed"
        return {"queued": "pending"}.get(self.state, self.state)


@dataclass
class FakeRequests:
    rows: dict[str, _Row] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    # Per-call failure plans: "drop" = the call takes effect, the answer is lost;
    # "unreachable" = the call never arrives.
    plan: dict[str, list[str]] = field(default_factory=dict)

    def _fault(self, name: str) -> str | None:
        queue = self.plan.get(name)
        return queue.pop(0) if queue else None

    def _row(self, rid: str, row: _Row) -> RequestRow:
        return RequestRow(
            request_id=rid,
            status=row.status(),
            result=None if row.acked else row.result,
            reject_reason=row.reject_reason,
        )

    async def create(self, *, request_id: str, **_: Any) -> RequestRow:
        self.calls.append("create")
        fault = self._fault("create")
        if fault == "unreachable":
            raise TurnRequestUnreachableError("create")
        row = self.rows.setdefault(request_id, _Row(state="queued"))
        if fault == "drop":
            raise TurnRequestUnreachableError("create answer lost")
        return self._row(request_id, row)

    async def withdraw(self, *, request_id: str, **_: Any) -> tuple[WithdrawOutcome, RequestRow]:
        self.calls.append("withdraw")
        fault = self._fault("withdraw")
        if fault == "unreachable":
            raise TurnRequestUnreachableError("withdraw")
        row = self.rows.get(request_id)
        if row is None:
            row = self.rows[request_id] = _Row(state="withdrawn", origin="withdraw")
        elif row.state == "queued":
            row.state = "withdrawn"
        if fault == "drop":
            raise TurnRequestUnreachableError("withdraw answer lost")
        outcome: WithdrawOutcome
        if row.state in ("withdrawn", "rejected"):
            outcome = "withdrawn"
        elif row.state == "claimed":
            outcome = "claimed"
        else:
            outcome = "completed"
        return outcome, self._row(request_id, row)

    async def status(self, request_id: str) -> RequestRow | None:
        self.calls.append("status")
        if self._fault("status") == "unreachable":
            raise TurnRequestUnreachableError("status")
        row = self.rows.get(request_id)
        return None if row is None else self._row(request_id, row)

    async def ack(self, request_id: str) -> RequestRow | None:
        self.calls.append("ack")
        fault = self._fault("ack")
        if fault == "unreachable":
            raise TurnRequestUnreachableError("ack")
        row = self.rows.get(request_id)
        if row is None:
            return None
        row.acked = True
        row.result = None
        if fault == "drop":
            raise TurnRequestUnreachableError("ack answer lost")
        return self._row(request_id, row)

    async def mark_lost(self, request_id: str) -> bool:
        self.calls.append("mark_lost")
        row = self.rows.get(request_id)
        if row is None or row.state != "claimed":
            return False
        row.state = "lost"
        return True

    # executor side
    def claim(self, request_id: str) -> bool:
        row = self.rows.get(request_id)
        if row is None or row.state != "queued":
            return False
        row.state = "claimed"
        return True

    def complete(self, request_id: str, result: dict[str, Any]) -> None:
        row = self.rows[request_id]
        assert row.state == "claimed"
        row.state = "done"
        row.result = result


@dataclass
class FakePoster:
    """One post per ``(thread, key)``; a replay answers the stored msg-id and no body."""

    posts: list[dict[str, Any]] = field(default_factory=list)
    by_key: dict[tuple[str, str], str] = field(default_factory=dict)
    plan: list[str] = field(default_factory=list)
    calls: int = 0
    msg_type: str = "report"
    seen_options: list[dict[str, Any]] = field(default_factory=list)

    def post_options(self, *, body: str) -> Mapping[str, Any]:
        return {"msg_type": self.msg_type, "disposition": None}

    def human_post(self, body: str) -> None:
        self.posts.append({"msg_id": f"msg-{len(self.posts) + 1}", "body": body, "key": None})

    def land(self, thread_id: str, key: str, body: str) -> tuple[str, bool]:
        stored = self.by_key.get((thread_id, key))
        if stored is not None:
            return stored, True
        msg_id = f"msg-{len(self.posts) + 1}"
        self.posts.append({"msg_id": msg_id, "body": body, "key": key})
        self.by_key[(thread_id, key)] = msg_id
        return msg_id, False

    async def post(
        self,
        *,
        project: str,
        thread_id: str,
        author: str,
        role: str,
        body: str,
        reply_to: str,
        idempotency_key: str,
        options: Mapping[str, Any],
    ) -> PostAnswer:
        self.calls += 1
        self.seen_options.append(dict(options))
        fault = self.plan.pop(0) if self.plan else None
        if fault == "unreachable":
            raise TurnRequestUnreachableError("post")
        if fault == "resolved":
            raise ThreadResolvedError("thread is resolved")
        if fault == "delayed":
            # The request is in flight and lands later (Einstein msg-10792); the caller sees
            # no answer now.
            raise ConnectionError("post timed out")
        msg_id, replayed = self.land(thread_id, idempotency_key, body)
        if fault == "drop":
            raise ConnectionError("post answer lost")
        return PostAnswer(msg_id=msg_id, replayed=replayed)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class _Driver(RemoteTurnDriver):
    """``_start`` sets the id the next dispatch mints."""

    next_id = "r1"


def _driver(
    tmp_path: Path,
    requests: FakeRequests,
    poster: FakePoster,
    *,
    live: Callable[[str], bool] = lambda _name: True,
) -> _Driver:
    # The driver records every dispatch in conductor-inflight.json, which must exist (4c-3b).
    inflight = tmp_path / "conductor-inflight.json"
    if not inflight.exists():
        inflight.write_text("{}", encoding="utf-8")
    d = _Driver(
        store=InflightStore(tmp_path),
        requests=requests,
        poster=poster,
        executor_live=live,
        new_id=lambda: d.next_id,
    )
    return d


_START_KW: dict[str, Any] = {
    "project": PROJECT,
    "thread_id": THREAD,
    "executor": EXECUTOR,
    "tag": "executor/v1",
    "handoff_msg_id": "msg-100",
    "author": "implementer-1",
    "role": "implementer",
    "payload": {"k": "v"},
}


def _start(driver: _Driver, request_id: str = "r1") -> Any:
    driver.next_id = request_id
    return _run(driver.start(**_START_KW))


def _result(body: str = BODY, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "body": body, "git": {}, **extra}


# --- happy path ---------------------------------------------------------------------------------


def test_full_cycle_posts_once_acks_and_clears(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    assert isinstance(_start(d), Pending)
    assert d.inflight() is not None and d.inflight().state == "sent"  # type: ignore[union-attr]
    assert isinstance(_run(d.step()), Pending)  # pending
    assert req.claim("r1")
    assert isinstance(_run(d.step()), Pending)
    assert d.inflight().state == "claimed"  # type: ignore[union-attr]
    req.complete("r1", _result())
    out = _run(d.step())
    assert isinstance(out, Posted)
    assert [p["key"] for p in poster.posts] == [idempotency_key("r1")]
    assert poster.posts[0]["body"].endswith(
        "<!-- source: executor=sg-proof-dev-01 · request_id=r1 -->"
    )
    assert req.rows["r1"].acked and req.rows["r1"].result is None
    assert d.inflight().state == "posted"  # type: ignore[union-attr]
    d.settle("r1")
    assert d.inflight() is None
    assert isinstance(_run(d.step()), Idle)


def test_record_is_saved_creating_before_the_create_call(tmp_path: Path) -> None:
    seen: list[str | None] = []
    store = InflightStore(tmp_path)

    class Probe(FakeRequests):
        async def create(self, *, request_id: str, **kw: Any) -> RequestRow:
            rec = store.load()
            seen.append(None if rec is None else rec.state)
            return await super().create(request_id=request_id, **kw)

    _start(_driver(tmp_path, Probe(), FakePoster()))
    assert seen == ["creating"]


# --- creating recovery (v3 §3 (a)-(d), v4 §4 (e)(f)) --------------------------------------------


def _crashed_in_creating(tmp_path: Path) -> None:
    InflightStore(tmp_path).save(
        InflightRemote(
            request_id="r1",
            project=PROJECT,
            thread_id=THREAD,
            executor=EXECUTOR,
            tag="executor/v1",
            handoff_msg_id="msg-100",
            author="implementer-1",
            role="implementer",
            state="creating",
        )
    )


def test_a_saved_then_stopped_before_create_tombstones_and_late_create_never_runs(
    tmp_path: Path,
) -> None:
    req = FakeRequests()
    _crashed_in_creating(tmp_path)
    out = _run(_driver(tmp_path, req, FakePoster()).step())
    assert isinstance(out, Reselect)
    assert req.rows["r1"].origin == "withdraw" and req.rows["r1"].state == "withdrawn"
    # (d) the delayed create arrives after the tombstone: it creates nothing runnable.
    _run(req.create(request_id="r1"))
    assert not req.claim("r1")
    # Re-selection runs under a new id, once.
    d = _driver(tmp_path, req, FakePoster())
    _start(d, request_id="r2")
    assert sorted(req.rows) == ["r1", "r2"]


def test_b_create_answer_lost_then_restart_withdraws(tmp_path: Path) -> None:
    req = FakeRequests(plan={"create": ["drop"]})
    out = _start(_driver(tmp_path, req, FakePoster()))
    assert isinstance(out, Pending)
    assert InflightStore(tmp_path).load().state == "creating"  # type: ignore[union-attr]
    out = _run(_driver(tmp_path, req, FakePoster()).step())
    assert isinstance(out, Reselect)
    assert not req.claim("r1")


def test_c_claimed_before_withdraw_is_not_redelivered(tmp_path: Path) -> None:
    req = FakeRequests(plan={"create": ["drop"]})
    _start(_driver(tmp_path, req, FakePoster()))
    assert req.claim("r1")
    out = _run(_driver(tmp_path, req, FakePoster()).step())
    assert isinstance(out, Pending)
    assert InflightStore(tmp_path).load().state == "claimed"  # type: ignore[union-attr]
    assert req.calls.count("create") == 1


def test_e_withdraw_answer_lost_is_resent_and_one_tombstone(tmp_path: Path) -> None:
    req = FakeRequests(plan={"withdraw": ["drop"]})
    _crashed_in_creating(tmp_path)
    assert isinstance(_run(_driver(tmp_path, req, FakePoster()).step()), Pending)
    assert InflightStore(tmp_path).load().state == "creating"  # type: ignore[union-attr]
    assert isinstance(_run(_driver(tmp_path, req, FakePoster()).step()), Reselect)
    assert list(req.rows) == ["r1"]


def test_f_completed_while_create_answer_was_lost_is_posted_not_redelivered(
    tmp_path: Path,
) -> None:
    req, poster = FakeRequests(plan={"create": ["drop"]}), FakePoster()
    _start(_driver(tmp_path, req, poster))
    req.claim("r1")
    req.complete("r1", _result())
    out = _run(_driver(tmp_path, req, poster).step())
    assert isinstance(out, Posted)
    assert len(poster.posts) == 1 and req.calls.count("create") == 1


# --- sent: pending, D5 pre-claim, rejected (v5 (i)) ---------------------------------------------


def test_i_pending_three_ticks_waits_then_offline_withdraws_and_reselects_once(
    tmp_path: Path,
) -> None:
    req = FakeRequests()
    live = {"up": True}
    d = _driver(tmp_path, req, FakePoster(), live=lambda _n: live["up"])
    _start(d)
    for _ in range(3):
        assert isinstance(_run(d.step()), Pending)
    assert req.calls.count("create") == 1 and "withdraw" not in req.calls
    live["up"] = False
    assert isinstance(_run(d.step()), Reselect)
    assert req.calls.count("withdraw") == 1
    assert d.inflight() is None


def test_pre_claim_withdraw_losing_to_a_claim_does_not_reselect(tmp_path: Path) -> None:
    req = FakeRequests()
    d = _driver(tmp_path, req, FakePoster(), live=lambda _n: False)
    _start(d)

    original = req.withdraw

    async def claim_first(**kw: Any) -> tuple[WithdrawOutcome, RequestRow]:
        req.claim("r1")
        return await original(**kw)

    req.withdraw = claim_first  # type: ignore[method-assign]
    out = _run(d.step())
    assert isinstance(out, Pending)
    assert d.inflight().state == "claimed"  # type: ignore[union-attr]


def test_rejected_before_claim_reselects(tmp_path: Path) -> None:
    req = FakeRequests()
    d = _driver(tmp_path, req, FakePoster())
    _start(d)
    req.rows["r1"].state = "rejected"
    req.rows["r1"].reject_reason = "実行機バージョン不一致: 手元 v1 / 依頼 v2"
    out = _run(d.step())
    assert isinstance(out, Reselect) and "バージョン不一致" in out.detail
    assert d.inflight() is None


# --- claimed: D5 lost ---------------------------------------------------------------------------


def test_claimed_and_report_expired_parks_executor_lost_without_retry(tmp_path: Path) -> None:
    req = FakeRequests()
    live = {"up": True}
    d = _driver(tmp_path, req, FakePoster(), live=lambda _n: live["up"])
    _start(d)
    req.claim("r1")
    _run(d.step())
    live["up"] = False
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.lost"
    assert "実行機喪失" in out.reason
    assert req.rows["r1"].state == "lost"
    assert req.calls.count("create") == 1
    assert "ack" not in req.calls
    d.settle("r1")
    assert d.inflight() is None


def test_completion_racing_mark_lost_is_posted(tmp_path: Path) -> None:
    """Einstein PR #702 finding 1: the executor completes between ``status`` (claimed) and
    ``mark_lost``; the refused transition keeps ``claimed`` and the result is posted."""
    req, poster = FakeRequests(), FakePoster()
    live = {"up": True}
    d = _driver(tmp_path, req, poster, live=lambda _n: live["up"])
    _start(d)
    req.claim("r1")
    _run(d.step())
    live["up"] = False
    original = req.mark_lost

    async def complete_first(request_id: str) -> bool:
        req.complete(request_id, _result())
        return await original(request_id)

    req.mark_lost = complete_first  # type: ignore[method-assign]
    out = _run(d.step())
    assert isinstance(out, Pending)
    assert d.inflight().state == "claimed"  # type: ignore[union-attr]
    assert req.rows["r1"].state == "done"
    out = _run(d.step())
    assert isinstance(out, Posted) and len(poster.posts) == 1
    assert req.rows["r1"].acked


# --- posting / posted (v5 (l)(m), v6 (j')(k')(n)) -----------------------------------------------


def _to_posting(tmp_path: Path, req: FakeRequests, poster: FakePoster) -> _Driver:
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", _result())
    return d


def test_j_post_landed_answer_lost_humans_posted_resend_returns_same_msg(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster(plan=["drop"])
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Pending)
    assert InflightStore(tmp_path).load().state == "posting"  # type: ignore[union-attr]
    poster.human_post("a human")
    poster.human_post("another human")
    out = _run(_driver(tmp_path, req, poster).step())
    assert isinstance(out, Posted) and out.replayed
    remote = [p for p in poster.posts if p["key"] is not None]
    assert len(remote) == 1 and out.msg_id == remote[0]["msg_id"]
    assert req.rows["r1"].acked


def test_k_resend_unreachable_stays_posting_then_one_post(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster(plan=["drop", "unreachable"])
    d = _to_posting(tmp_path, req, poster)
    _run(d.step())
    assert isinstance(_run(d.step()), Pending)
    assert InflightStore(tmp_path).load().state == "posting"  # type: ignore[union-attr]
    assert isinstance(_run(d.step()), Posted)
    assert len([p for p in poster.posts if p["key"]]) == 1


def test_n_delayed_first_post_landing_after_the_resend_is_one_post(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster(plan=["delayed"])
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Pending)
    out = _run(d.step())  # the recovery re-send lands first
    assert isinstance(out, Posted) and not out.replayed
    # the delayed first request lands now, under the same key
    late_id, late_replayed = poster.land(THREAD, idempotency_key("r1"), out.body)
    assert late_replayed and late_id == out.msg_id
    assert len([p for p in poster.posts if p["key"]]) == 1


def test_n_restart_between_post_and_posted_replays_without_body_same_handoff(
    tmp_path: Path,
) -> None:
    """msg-12065 §1: the post is stored, the Conductor stops before ``posted``; a new
    Conductor (nothing in memory) re-fetches by ``status``, re-composes, re-sends under the same
    key, gets a body-less replay — one post, same msg-id, same handoff, ``posted`` reached."""
    req = FakeRequests()
    poster = FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", _result())

    class StopAfterPost(FakePoster):
        async def post(self, **kw: Any) -> PostAnswer:
            await poster.post(**kw)  # stored at the far end
            raise _Crash  # the process dies before `posted` is written

    first = _driver(tmp_path, req, StopAfterPost())
    with pytest.raises(_Crash):
        _run(first.step())
    del first
    assert InflightStore(tmp_path).load().state == "posting"  # type: ignore[union-attr]
    first_body = poster.posts[0]["body"]

    restarted = _driver(tmp_path, req, poster)
    out = _run(restarted.step())
    assert isinstance(out, Posted) and out.replayed
    assert len(poster.posts) == 1
    assert out.msg_id == poster.posts[0]["msg_id"]
    assert parse_next_token(out.body) == parse_next_token(first_body) == "Bohr"
    assert out.body == first_body
    assert InflightStore(tmp_path).load().state == "posted"  # type: ignore[union-attr]
    restarted.settle("r1")
    assert InflightStore(tmp_path).load() is None


def test_crash_after_posted_saved_redelivers_posted(tmp_path: Path) -> None:
    """Einstein PR #702 finding 3: the process dies right after ``posted`` is saved (before
    the caller sees the outcome); the restarted driver returns the same ``Posted`` without
    fetching or posting again."""
    req, poster = FakeRequests(), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    original_ack = req.ack

    async def die(request_id: str) -> RequestRow | None:
        raise _Crash

    req.ack = die  # type: ignore[method-assign]
    with pytest.raises(_Crash):
        _run(d.step())
    req.ack = original_ack  # type: ignore[method-assign]
    req.calls.clear()
    out = _run(_driver(tmp_path, req, poster).step())
    assert isinstance(out, Posted) and out.msg_id == poster.posts[0]["msg_id"]
    assert parse_next_token(out.body) == "Bohr"
    assert out.result["body"] == BODY
    assert req.calls == ["ack"] and len(poster.posts) == 1


def test_outcome_is_redelivered_until_settled(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    first = _run(d.step())
    assert isinstance(first, Posted)
    req.calls.clear()
    again = _run(_driver(tmp_path, req, poster).step())
    assert again == first
    assert req.calls == [] and poster.calls == 1  # acked already: no Magickit call
    with pytest.raises(RuntimeError):
        _start(d, request_id="r2")
    with pytest.raises(ValueError):
        d.settle("r2")
    d.settle("r1")
    d.settle("r1")  # repeated settle: nothing in flight, nothing to do
    assert isinstance(_run(d.step()), Idle)


def test_settle_before_the_ack_is_answered_acks_then_clears(tmp_path: Path) -> None:
    req, poster = FakeRequests(plan={"ack": ["unreachable", "unreachable"]}), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Posted)
    d.settle("r1")
    rec = d.inflight()
    assert rec is not None and rec.delivered and not rec.acked
    assert isinstance(_run(d.step()), Pending)  # ack unreachable again
    assert isinstance(_run(d.step()), Idle)
    assert req.rows["r1"].acked and d.inflight() is None
    assert len(poster.posts) == 1


def test_settle_refuses_a_request_still_running(tmp_path: Path) -> None:
    d = _driver(tmp_path, FakeRequests(), FakePoster())
    _start(d)
    with pytest.raises(ValueError):
        d.settle("r1")


def test_post_options_are_saved_before_the_first_send_and_reused(tmp_path: Path) -> None:
    """Einstein PR #702 finding 8: a restart under another poster configuration re-sends the
    options saved before the first send."""
    req = FakeRequests()
    poster = FakePoster(plan=["drop"], msg_type="report")
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Pending)
    assert d.inflight().post_options == {  # type: ignore[union-attr]
        "msg_type": "report",
        "disposition": None,
    }
    other = FakePoster(msg_type="comment", by_key=poster.by_key, posts=poster.posts)
    out = _run(_driver(tmp_path, req, other).step())
    assert isinstance(out, Posted) and out.replayed
    assert other.seen_options == [{"msg_type": "report", "disposition": None}]


def test_compose_is_deterministic() -> None:
    rec = InflightRemote(
        request_id="r1",
        project=PROJECT,
        thread_id=THREAD,
        executor=EXECUTOR,
        tag="executor/v1",
        handoff_msg_id="msg-100",
        author="implementer-1",
        role="implementer",
        state="posting",
    )
    result: Mapping[str, Any] = _result()
    assert compose_remote_post(result, rec) == compose_remote_post(dict(result), rec)
    assert compose_remote_post(result, rec).rstrip().splitlines()[-1] == (
        "<!-- source: executor=sg-proof-dev-01 · request_id=r1 -->"
    )


def test_l_ack_succeeded_then_stopped_does_not_fetch_again(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _to_posting(tmp_path, req, poster)

    original_ack = req.ack

    async def ack_then_die(request_id: str) -> RequestRow | None:
        await original_ack(request_id)
        raise _Crash

    req.ack = ack_then_die  # type: ignore[method-assign]
    with pytest.raises(_Crash):
        _run(d.step())
    assert InflightStore(tmp_path).load().state == "posted"  # type: ignore[union-attr]
    req.ack = original_ack  # type: ignore[method-assign]
    req.calls.clear()
    out = _run(_driver(tmp_path, req, poster).step())
    assert isinstance(out, Posted)
    assert req.calls == ["ack"]  # the result is not fetched again (v5 §2)
    assert InflightStore(tmp_path).load().acked  # type: ignore[union-attr]
    assert len(poster.posts) == 1


def test_m_ack_answer_lost_still_delivers_posted(tmp_path: Path) -> None:
    """Einstein PR #702 finding 4: a lost ack answer neither holds back nor erases ``Posted``;
    the ack is re-sent and nothing is posted again."""
    req, poster = FakeRequests(plan={"ack": ["drop"]}), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    first = _run(d.step())  # posted, ack answer lost
    assert isinstance(first, Posted)
    rec = InflightStore(tmp_path).load()
    assert rec is not None and rec.state == "posted" and not rec.acked
    again = _run(d.step())  # the ack is re-sent; the same outcome is returned
    assert again == first
    assert InflightStore(tmp_path).load().acked  # type: ignore[union-attr]
    assert len(poster.posts) == 1 and poster.calls == 1
    d.settle("r1")
    assert InflightStore(tmp_path).load() is None


def test_failed_turn_parks_and_acks_without_posting(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", {"ok": False, "body": "", "error": "runner raised"})
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.turn_failed"
    assert "runner raised" in out.reason
    assert poster.posts == [] and req.rows["r1"].acked
    d.settle("r1")
    assert d.inflight() is None


@pytest.mark.parametrize("path", ["turn_failed", "thread_resolved"])
def test_ack_answer_lost_on_a_park_still_delivers_the_park(tmp_path: Path, path: str) -> None:
    """Einstein PR #702 finding 2: the ack takes effect and its answer is lost; the park code
    was saved before the ack, so every later tick (and a restart) still returns it."""
    req = FakeRequests(plan={"ack": ["drop"]})
    poster = FakePoster(plan=["resolved"] if path == "thread_resolved" else [])
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    if path == "turn_failed":
        req.complete("r1", {"ok": False, "body": "", "error": "runner raised"})
    else:
        req.complete("r1", _result())
    first = _run(d.step())
    assert isinstance(first, RemotePark) and first.code == f"executor.{path}"
    assert req.rows["r1"].acked
    req.calls.clear()
    again = _run(_driver(tmp_path, req, poster).step())
    assert again == first
    assert req.calls == ["ack"]  # the ack is re-sent; the result is never fetched again
    assert poster.posts == []


def test_resolved_thread_logs_body_and_parks_with_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    req, poster = FakeRequests(), FakePoster(plan=["resolved"])
    d = _to_posting(tmp_path, req, poster)
    with caplog.at_level(logging.ERROR):
        out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.thread_resolved"
    assert "Did the work." in caplog.text and "r1" in caplog.text
    assert out.body is not None and out.body.startswith("Did the work.")
    assert poster.posts == [] and req.rows["r1"].acked
    d.settle("r1")
    assert d.inflight() is None


@pytest.mark.parametrize("result", [{"ok": True, "body": 42}, {}, {"ok": "yes", "body": "b"}])
def test_malformed_result_is_kept_not_posted(
    tmp_path: Path, result: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Einstein PR #702 finding 6: a completed result of the wrong shape is neither posted nor
    acked; the record stays ``posting`` and the error is logged."""
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", result)
    with caplog.at_level(logging.ERROR):
        out = _run(d.step())
    assert isinstance(out, Pending) and "malformed" in out.detail
    assert "malformed result" in caplog.text
    assert poster.posts == [] and not req.rows["r1"].acked
    assert d.inflight().state == "posting"  # type: ignore[union-attr]


def test_compose_refuses_a_non_string_body() -> None:
    rec = InflightRemote(
        request_id="r1",
        project=PROJECT,
        thread_id=THREAD,
        executor=EXECUTOR,
        tag="executor/v1",
        handoff_msg_id="msg-100",
        author="implementer-1",
        role="implementer",
        state="posting",
    )
    with pytest.raises(TypeError):
        compose_remote_post({"ok": True, "body": 42}, rec)


def test_acked_elsewhere_parks_instead_of_dropping(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", _result())
    req.rows["r1"].acked = True
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.result_acked_elsewhere"
    assert poster.posts == []


def test_reserved_executor_clears_and_reselects(tmp_path: Path) -> None:
    """Einstein PR #702 finding 9: ``executor_reserved`` clears the saved ``creating`` record,
    returns ``Reselect``, sends no withdraw on the next tick, and a fresh id dispatches."""
    req = FakeRequests()
    original = req.create

    async def reserved(**kw: Any) -> RequestRow:
        req.calls.append("create")
        raise TurnRequestConflictError("executor_reserved")

    req.create = reserved  # type: ignore[method-assign]
    d = _driver(tmp_path, req, FakePoster())
    out = _start(d)
    assert isinstance(out, Reselect) and "reserved" in out.detail
    assert d.inflight() is None
    assert isinstance(_run(d.step()), Idle)
    assert "withdraw" not in req.calls
    req.create = original  # type: ignore[method-assign]
    assert isinstance(_start(d, request_id="r2"), Pending)
    assert d.inflight().request_id == "r2"  # type: ignore[union-attr]
    assert list(req.rows) == ["r2"]


def test_request_id_mismatch_parks_and_never_withdraws(tmp_path: Path) -> None:
    """PR #716 finding 1: park; no withdraw, poll or ack, even after a restart."""
    req = FakeRequests()
    req.rows["r1"] = _Row(state="queued")
    original = req.create

    async def mismatch(**kw: Any) -> RequestRow:
        req.calls.append("create")
        raise TurnRequestConflictError("request_id_mismatch")

    req.create = mismatch  # type: ignore[method-assign]
    out = _start(_driver(tmp_path, req, FakePoster()))
    assert isinstance(out, RemotePark) and out.code == "executor.request_id_conflict"
    assert out.body is None
    restarted = _driver(tmp_path, req, FakePoster())
    again = _run(restarted.step())
    assert again == out
    assert restarted.inflight().state == "parked"  # type: ignore[union-attr]
    assert req.calls == ["create"]
    assert req.rows["r1"].state == "queued" and not req.rows["r1"].acked
    restarted.settle("r1")
    assert restarted.inflight() is None
    assert isinstance(_run(restarted.step()), Idle)
    req.create = original  # type: ignore[method-assign]
    assert isinstance(_start(restarted, request_id="r2"), Pending)
    assert "withdraw" not in req.calls and "ack" not in req.calls


def test_request_id_mismatch_cleanup_failure_never_withdraws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #761 gate round 4, obj 3: the dispatch cleanup raises (a lock timeout, an unreadable
    file) after ``request_id_mismatch``; the saved state is already ``parked``, so a restarted
    driver's step never withdraws, polls or acks the other request."""
    from spirrow_mindwire.executor_pool import remote as remote_mod

    req = FakeRequests()
    req.rows["r1"] = _Row(state="queued")

    async def mismatch(**kw: Any) -> RequestRow:
        req.calls.append("create")
        raise TurnRequestConflictError("request_id_mismatch")

    def cleanup_fails(*_a: Any, **_k: Any) -> None:
        raise TimeoutError("writer lock")

    req.create = mismatch  # type: ignore[method-assign]
    monkeypatch.setattr(remote_mod, "forget_dispatch", cleanup_fails)
    with pytest.raises(TimeoutError):
        _start(_driver(tmp_path, req, FakePoster()))
    restarted = _driver(tmp_path, req, FakePoster())
    assert restarted.inflight().state == "parked"  # type: ignore[union-attr]
    again = _run(restarted.step())
    assert isinstance(again, RemotePark) and again.code == "executor.request_id_conflict"
    assert req.calls == ["create"]
    assert req.rows["r1"].state == "queued" and not req.rows["r1"].acked


def test_start_takes_no_caller_id_and_mints_fresh_ones(tmp_path: Path) -> None:
    """PR #718 finding 1 (cut): ids are minted, never supplied."""
    assert "request_id" not in inspect.signature(RemoteTurnDriver.start).parameters
    (tmp_path / "conductor-inflight.json").write_text("{}", encoding="utf-8")
    req = FakeRequests()
    d = RemoteTurnDriver(
        store=InflightStore(tmp_path),
        requests=req,
        poster=FakePoster(),
        executor_live=lambda _name: True,
    )
    with pytest.raises(TypeError):
        _run(d.start(request_id="r1", **_START_KW))  # type: ignore[call-arg]
    assert d.inflight() is None and req.calls == []
    assert isinstance(_run(d.start(**_START_KW)), Pending)
    first = d.inflight().request_id  # type: ignore[union-attr]
    InflightStore(tmp_path).save(None)
    # Another thread: the first one still holds its dispatch records (PR #761 gate round 3, obj 1).
    assert isinstance(_run(d.start(**{**_START_KW, "thread_id": "T-other"})), Pending)
    second = d.inflight().request_id  # type: ignore[union-attr]
    assert first != second
    assert all(re.fullmatch(r"[0-9a-f]{32}", i) for i in (first, second))
    assert sorted(req.rows) == sorted([first, second])


def test_other_create_conflicts_propagate_and_keep_creating(tmp_path: Path) -> None:
    req = FakeRequests()

    async def occupied(**kw: Any) -> RequestRow:
        raise TurnRequestConflictError("thread_occupied")

    req.create = occupied  # type: ignore[method-assign]
    d = _driver(tmp_path, req, FakePoster())
    with pytest.raises(TurnRequestConflictError):
        _start(d)
    assert d.inflight().state == "creating"  # type: ignore[union-attr]


def test_magickit_unreachable_holds_the_record(tmp_path: Path) -> None:
    req = FakeRequests()
    d = _driver(tmp_path, req, FakePoster())
    _start(d)
    req.plan["status"] = ["unreachable"]
    assert isinstance(_run(d.step()), Pending)
    assert d.inflight().state == "sent"  # type: ignore[union-attr]


def test_start_refuses_a_second_inflight(tmp_path: Path) -> None:
    d = _driver(tmp_path, FakeRequests(), FakePoster())
    _start(d)
    with pytest.raises(RuntimeError):
        _start(d, request_id="r2")


_REC = {
    "request_id": "r1",
    "project": PROJECT,
    "thread_id": THREAD,
    "executor": EXECUTOR,
    "tag": "executor/v1",
    "handoff_msg_id": "msg-100",
    "author": "implementer-1",
    "role": "implementer",
}


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"version": 2, "inflight": None},
        {"version": 1},  # Einstein PR #702 finding 5: a missing field is not "idle"
        {"version": 1, "inflight": {**_REC, "state": "flying"}},
        {"version": 1, "inflight": {**_REC, "state": "posted"}},  # terminal without outcome
        {"version": 1, "inflight": {**_REC, "state": "sent", "extra": 1}},
    ],
)
def test_malformed_inflight_file_raises(tmp_path: Path, content: dict[str, Any]) -> None:
    (tmp_path / "executor-pool-inflight.json").write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(ValueError):
        InflightStore(tmp_path).load()


def test_explicit_null_inflight_is_idle(tmp_path: Path) -> None:
    store = InflightStore(tmp_path)
    store.save(None)
    assert json.loads(store.path.read_text(encoding="utf-8")) == {"inflight": None, "version": 1}
    assert store.load() is None


def test_record_keeps_no_request_payload(tmp_path: Path) -> None:
    _start(_driver(tmp_path, FakeRequests(), FakePoster()))
    saved = json.loads((tmp_path / "executor-pool-inflight.json").read_text(encoding="utf-8"))
    assert "payload" not in saved["inflight"]


# --- PR-gate round 2 ----------------------------------------------------------------------------

_CONFLICT = {
    **_REC,
    "state": "parked",
    "outcome": {"code": "executor.request_id_conflict", "reason": "r", "body": None},
}
_POSTED_OUT = {
    "msg_id": "msg-7",
    "body": BODY,
    "result": {"ok": True, "body": BODY},
    "replayed": False,
}


@pytest.mark.parametrize(
    "inflight",
    [
        # Einstein PR #702 round 2 finding 1: a truthy string flag is not "settled".
        {**_REC, "state": "posted", "outcome": _POSTED_OUT, "delivered": "false", "acked": False},
        {**_REC, "state": "posted", "outcome": _POSTED_OUT, "acked": 0},
        # An outcome missing its fields must not let the ack run before decoding fails.
        {**_REC, "state": "posted", "outcome": {}},
        {**_REC, "state": "parked", "outcome": {}},
        # The state is the discriminator: an outcome of the other state's form is refused.
        {**_REC, "state": "posted", "outcome": {"code": "x", "reason": "y", "body": None}},
        {**_REC, "state": "parked", "outcome": {"code": "x", "reason": "y", "body": 3}},
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "kind": "posted"}},
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "replayed": "no"}},
        # The saved result inside a posted outcome is validated too (round-3 finding 1).
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "result": {}}},
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "result": {"ok": True, "body": 42}}},
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "result": {"ok": False}}},
        {**_REC, "state": "posted", "outcome": {**_POSTED_OUT, "result": {"ok": 1, "body": "x"}}},
        # Non-terminal records carry no outcome and no settlement.
        {**_REC, "state": "posting", "acked": True},
        {**_REC, "state": "claimed", "delivered": True},
        {**_REC, "state": "sent", "outcome": _POSTED_OUT},
        {**_REC, "state": "sent", "request_id": 7},
        {**_REC, "state": "posting", "post_options": "report"},
        # PR #718 finding 4: a conflict park must be acked.
        {**_CONFLICT, "acked": False},
        _CONFLICT,
        {**_CONFLICT, "acked": False, "delivered": True},
    ],
)
def test_malformed_terminal_record_raises_before_any_ack(
    tmp_path: Path, inflight: dict[str, Any]
) -> None:
    (tmp_path / "executor-pool-inflight.json").write_text(
        json.dumps({"version": 1, "inflight": inflight}), encoding="utf-8"
    )
    req = FakeRequests(rows={"r1": _Row(state="done", result=_result())})
    d = _driver(tmp_path, req, FakePoster())
    with pytest.raises(ValueError):
        _run(d.step())
    assert req.calls == []
    assert not req.rows["r1"].acked
    assert (tmp_path / "executor-pool-inflight.json").exists()


def test_well_formed_terminal_records_load(tmp_path: Path) -> None:
    store = InflightStore(tmp_path)
    for inflight in (
        {**_REC, "state": "posted", "outcome": _POSTED_OUT},
        {**_REC, "state": "parked", "outcome": {"code": "c", "reason": "r", "body": None}},
        {
            **_REC,
            "state": "parked",
            "outcome": {"code": "c", "reason": "r", "body": "b"},
            "acked": True,
        },
        {**_CONFLICT, "acked": True},
    ):
        store.path.write_text(json.dumps({"version": 1, "inflight": inflight}), encoding="utf-8")
        rec = store.load()
        assert rec is not None and rec.state == inflight["state"]


def _ack_refused(req: FakeRequests) -> None:
    async def refused(request_id: str) -> RequestRow | None:
        req.calls.append("ack")
        raise TurnRequestConflictError("not_completed")

    req.ack = refused  # type: ignore[method-assign]


def _ack_contradicts(req: FakeRequests) -> None:
    async def completed(request_id: str) -> RequestRow | None:
        req.calls.append("ack")
        return RequestRow(request_id=request_id, status="completed", result=_result())

    req.ack = completed  # type: ignore[method-assign]


@pytest.mark.parametrize("fault", [_ack_refused, _ack_contradicts])
def test_unconfirmed_ack_still_delivers_and_stays_owed(
    tmp_path: Path, fault: Callable[[FakeRequests], None]
) -> None:
    """Einstein PR #702 round 2 findings 2 and 3: a 409 ``not_completed`` ack, or a 200 ack
    whose row is not ``acked``, neither holds back ``Posted`` nor counts as acknowledged; the
    ack stays outstanding past ``settle`` and is re-sent until Magickit confirms it."""
    req, poster = FakeRequests(), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    real_ack = req.ack
    fault(req)
    first = _run(d.step())
    assert isinstance(first, Posted)
    assert not InflightStore(tmp_path).load().acked  # type: ignore[union-attr]
    assert _run(d.step()) == first  # re-delivered; ack tried again, still unconfirmed
    assert req.calls.count("ack") == 2
    d.settle("r1")
    rec = InflightStore(tmp_path).load()
    assert rec is not None and rec.delivered and not rec.acked
    assert isinstance(_run(d.step()), Pending)  # settled, ack still owed
    req.ack = real_ack  # type: ignore[method-assign]
    assert isinstance(_run(d.step()), Idle)
    assert req.rows["r1"].acked and InflightStore(tmp_path).load() is None
    assert len(poster.posts) == 1


def test_unconfirmed_ack_still_delivers_a_park(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", {"ok": False, "body": "", "error": "runner raised"})
    _ack_refused(req)
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.turn_failed"
    assert _run(d.step()) == out


def test_acked_elsewhere_after_lost_post_answer_is_unknown(tmp_path: Path) -> None:
    """Einstein PR #702 round 2 finding 4: the post landed but its answer was lost; someone
    else then acks. The park must not claim the reply was never posted."""
    req, poster = FakeRequests(), FakePoster(plan=["drop"])
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Pending)
    assert InflightStore(tmp_path).load().state == "posting"  # type: ignore[union-attr]
    assert len(poster.posts) == 1  # it landed
    req.rows["r1"].acked = True
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.result_acked_elsewhere"
    assert "unknown" in out.reason and "before this Conductor posted" not in out.reason
    assert idempotency_key("r1") in out.reason


def test_acked_elsewhere_before_any_post_says_none_was_posted(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", _result())
    req.rows["r1"].acked = True
    out = _run(d.step())
    assert isinstance(out, RemotePark) and "no reply was posted" in out.reason
