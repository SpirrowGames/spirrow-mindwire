"""The Conductor's remote-turn state machine (ADR-2026-10-09-23 unit 4c, design v3-v6).

Fakes stand in for Magickit's turn requests (#158) and the idempotent post (#175); each fake
keeps its contract (idempotent create, tombstone withdraw, ``status`` with ``pending`` /
``acked``, idempotent ``ack``, one post per ``(thread, key)`` answered without a body on a
replay). A "restart" is a new :class:`RemoteTurnDriver` on the same state directory: nothing in
memory carries over.
"""

from __future__ import annotations

import asyncio
import logging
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
    ) -> PostAnswer:
        self.calls += 1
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


def _driver(
    tmp_path: Path,
    requests: FakeRequests,
    poster: FakePoster,
    *,
    live: Callable[[str], bool] = lambda _name: True,
) -> RemoteTurnDriver:
    return RemoteTurnDriver(
        store=InflightStore(tmp_path),
        requests=requests,
        poster=poster,
        executor_live=live,
    )


def _start(driver: RemoteTurnDriver, request_id: str = "r1") -> Any:
    return _run(
        driver.start(
            project=PROJECT,
            thread_id=THREAD,
            executor=EXECUTOR,
            tag="executor/v1",
            handoff_msg_id="msg-100",
            author="implementer-1",
            role="implementer",
            payload={"k": "v"},
            request_id=request_id,
        )
    )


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
    assert d.inflight() is None


# --- posting / posted (v5 (l)(m), v6 (j')(k')(n)) -----------------------------------------------


def _to_posting(tmp_path: Path, req: FakeRequests, poster: FakePoster) -> RemoteTurnDriver:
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

    seen_states: list[str] = []

    async def on_posted(posted: Posted, rec: InflightRemote) -> None:
        seen_states.append(rec.state)

    restarted = RemoteTurnDriver(
        store=InflightStore(tmp_path),
        requests=req,
        poster=poster,
        executor_live=lambda _n: True,
        on_posted=on_posted,
    )
    out = _run(restarted.step())
    assert isinstance(out, Posted) and out.replayed
    assert len(poster.posts) == 1
    assert out.msg_id == poster.posts[0]["msg_id"]
    assert parse_next_token(out.body) == parse_next_token(first_body) == "Bohr"
    assert out.body == first_body
    assert seen_states == ["posted"]
    assert InflightStore(tmp_path).load() is None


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
    assert isinstance(out, Pending)
    assert req.calls == ["ack"]
    assert InflightStore(tmp_path).load() is None
    assert len(poster.posts) == 1


def test_m_ack_answer_lost_is_resent_and_never_reposts(tmp_path: Path) -> None:
    req, poster = FakeRequests(plan={"ack": ["drop"]}), FakePoster()
    d = _to_posting(tmp_path, req, poster)
    assert isinstance(_run(d.step()), Pending)  # posted, ack answer lost
    assert InflightStore(tmp_path).load().state == "posted"  # type: ignore[union-attr]
    _run(d.step())
    assert InflightStore(tmp_path).load() is None
    assert len(poster.posts) == 1 and poster.calls == 1


def test_failed_turn_parks_and_acks_without_posting(tmp_path: Path) -> None:
    req, poster = FakeRequests(), FakePoster()
    d = _driver(tmp_path, req, poster)
    _start(d)
    req.claim("r1")
    _run(d.step())
    req.complete("r1", {"ok": False, "body": "", "error": "runner raised"})
    out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.turn_failed"
    assert poster.posts == [] and req.rows["r1"].acked
    assert d.inflight() is None


def test_resolved_thread_logs_body_acks_and_clears(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    req, poster = FakeRequests(), FakePoster(plan=["resolved"])
    d = _to_posting(tmp_path, req, poster)
    with caplog.at_level(logging.ERROR):
        out = _run(d.step())
    assert isinstance(out, RemotePark) and out.code == "executor.thread_resolved"
    assert "Did the work." in caplog.text and "r1" in caplog.text
    assert poster.posts == [] and req.rows["r1"].acked
    assert d.inflight() is None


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


def test_unreadable_inflight_file_raises(tmp_path: Path) -> None:
    (tmp_path / "executor-pool-inflight.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        InflightStore(tmp_path).load()
