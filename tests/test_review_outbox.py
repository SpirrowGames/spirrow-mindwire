"""The PR gate's review outbox (T-gate-records-submitted-review-id C, msg-11042 / msg-11044).

Each stop / failure case checks the three things msg-11042 asked for: no re-POST, no review id
read back from GitHub is adopted, and the attempt is ``unrecorded`` or an ERROR is raised.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.github.client import GitHubHTTPError, PrRef, ReviewEvent, ReviewInfo
from spirrow_mindwire.github.reviews import LandedState, ReviewReceipt
from spirrow_mindwire.naysayer import review_outbox as outbox_mod
from spirrow_mindwire.naysayer.pr_review import NaysayerPrReviewDriver
from spirrow_mindwire.naysayer.review_outbox import (
    RECORD_KINDS,
    ReviewOutbox,
    ReviewOutboxCorruptError,
    ReviewOutboxError,
    ReviewOutboxLockedError,
    UnresolvedOutcomeError,
    validate_lines,
)
from spirrow_mindwire.stall_ledger.lock import LedgerLock

_LOGIN = "spirrowgames-ops"
_PR = PrRef(owner="o", repo="r", number=7)
_HEAD = "a" * 40


class _GitHub:
    """Scripted ``submit_review``: each step is ``"ok"``, ``"lost"`` (lands, response lost),
    a ``dict`` (returned as the response) or an exception (raised, nothing lands)."""

    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)
        self.posts: list[ReviewEvent] = []
        self.reviews: list[ReviewInfo] = []

    async def submit_review(
        self, pr: PrRef, *, event: ReviewEvent, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        self.posts.append(event)
        step = self._script.pop(0)
        if isinstance(step, BaseException):
            raise step
        rid = 9000 + len(self.posts)
        self.reviews.append(
            ReviewInfo(
                login=_LOGIN,
                state="COMMENTED" if event is ReviewEvent.COMMENT else "APPROVED",
                commit_id=commit_id,
                submitted_at=None,
                review_id=str(rid),
            )
        )
        if step == "lost":
            raise GitHubHTTPError("POST /reviews (review): connection reset")
        if isinstance(step, dict):
            return step
        return {"id": rid, "state": event.value}

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        return list(self.reviews)

    async def probe_identity(self) -> int:
        return 200


async def _no_sleep(_s: float) -> None:
    return None


def _driver(github: _GitHub, outbox: ReviewOutbox | None) -> NaysayerPrReviewDriver:
    return NaysayerPrReviewDriver(
        lexora=object(),  # type: ignore[arg-type]
        github=github,  # type: ignore[arg-type]
        review_login=_LOGIN,
        sleep=_no_sleep,
        review_outbox=outbox,
    )


def _receipt(event: ReviewEvent = ReviewEvent.APPROVE, head: str = _HEAD) -> ReviewReceipt:
    return ReviewReceipt(head_sha=head, event=event, chatroom_msg_id="msg-1", body="b")


def _outbox(tmp_path: Path, **kw: Any) -> ReviewOutbox:
    kw.setdefault("durable_root", tmp_path)
    return ReviewOutbox(tmp_path / "pr-gate" / "review-outbox.jsonl", sleep=_no_sleep, **kw)


def _records(outbox: ReviewOutbox) -> list[dict[str, Any]]:
    if not outbox.path.exists():
        return []
    return [json.loads(x) for x in outbox.path.read_text("ascii").splitlines()]


def _kinds(outbox: ReviewOutbox) -> list[str]:
    return [r["kind"] for r in _records(outbox)]


def test_record_kinds_are_the_four_of_the_design() -> None:
    assert RECORD_KINDS == ("intent", "submitted", "unrecorded", "superseded")


# --- the happy paths -------------------------------------------------------------------------


@pytest.mark.anyio
async def test_submit_records_review_id(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub(["ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "submitted"]
    assert recs[0]["pr"] == "o/r#7" and recs[0]["head_sha"] == _HEAD
    assert recs[0]["event"] == "APPROVE"
    assert recs[1]["attempt_id"] == recs[0]["attempt_id"]
    assert recs[1]["review_id"] == 9001


@pytest.mark.anyio
async def test_intent_is_written_before_the_post(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    seen: list[list[str]] = []

    class _Peek(_GitHub):
        async def submit_review(self, pr: PrRef, **kw: Any) -> dict[str, Any]:
            seen.append(_kinds(ob))
            return await super().submit_review(pr, **kw)

    await _driver(_Peek(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert seen == [["intent"]]


@pytest.mark.anyio
async def test_comment_fallback_supersedes_and_records(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    own = GitHubHTTPError("Can not approve your own pull request", status_code=422)
    gh = _GitHub([own, "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "superseded", "intent", "submitted"]
    first, sup, second, sub = recs
    assert sup["attempt_id"] == first["attempt_id"] and sup["by"] == second["attempt_id"]
    assert second["event"] == "COMMENT"
    assert sub["attempt_id"] == second["attempt_id"] and sub["review_id"] == 9002
    assert gh.posts == [ReviewEvent.APPROVE, ReviewEvent.COMMENT]


@pytest.mark.anyio
async def test_no_outbox_records_nothing_and_still_submits(tmp_path: Path) -> None:
    gh = _GitHub(["ok"])
    await _driver(gh, None)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]
    assert list(tmp_path.iterdir()) == []


# --- msg-11042 Obj-12-1: stops and failed writes ---------------------------------------------


@pytest.mark.anyio
async def test_intent_write_failure_blocks_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub(["ok"])

    def boom(self: Any, record: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("spirrow_mindwire.naysayer.review_outbox.OutboxSession._append_raw", boom)
    with pytest.raises(ReviewOutboxError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []


@pytest.mark.anyio
async def test_dangling_intent_same_head_is_unrecorded_and_not_reposted(tmp_path: Path) -> None:
    # The state a hard stop (kill, power loss) between the POST and ``submitted`` leaves: the
    # intent is on disk and the review is on GitHub. No code of ours ran after the POST.
    ob = _outbox(tmp_path)
    async with ob.session() as s:
        s.intent(pr="o/r#7", head_sha=_HEAD, event="APPROVE")
    gh = _GitHub(["ok"])
    gh.reviews.append(
        ReviewInfo(
            login=_LOGIN, state="APPROVED", commit_id=_HEAD, submitted_at=None, review_id="4242"
        )
    )
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []  # no re-POST
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["attempt_id"] == recs[0]["attempt_id"]
    assert recs[1]["pr"] == "o/r#7" and recs[1]["head_sha"] == _HEAD
    assert "4242" not in ob.path.read_text("ascii")  # GitHub's id is not adopted


@pytest.mark.anyio
async def test_cancelled_post_is_unrecorded(tmp_path: Path) -> None:
    # A soft stop (cancellation) during the POST still reaches the except: unrecorded.
    import asyncio

    ob = _outbox(tmp_path)
    gh = _GitHub([asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["reason"] == "submit-raised:CancelledError"
    assert recs[1]["outcome"] == "ambiguous"


@pytest.mark.anyio
async def test_dangling_intent_other_head_is_unrecorded_then_submits(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ob = _outbox(tmp_path)
    async with ob.session() as s:
        s.intent(pr="o/r#7", head_sha="b" * 40, event="APPROVE")
    gh = _GitHub(["ok"])
    with caplog.at_level(logging.ERROR):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert _kinds(ob) == ["intent", "unrecorded", "intent", "submitted"]
    assert gh.posts == [ReviewEvent.APPROVE]
    assert any("no terminal record" in r.message for r in caplog.records)


@pytest.mark.anyio
async def test_submitted_write_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub(["ok"])
    from spirrow_mindwire.naysayer import review_outbox as mod

    real = mod.OutboxSession._append_raw
    calls = {"n": 0}

    def fail_second(self: Any, record: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk error")
        real(self, record)

    monkeypatch.setattr(mod.OutboxSession, "_append_raw", fail_second)
    with pytest.raises(ReviewOutboxError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]  # exactly one POST, no re-POST
    assert _kinds(ob) == ["intent"]  # left open: the next run marks it unrecorded
    monkeypatch.undo()
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(_GitHub(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert _kinds(ob) == ["intent", "unrecorded"]


@pytest.mark.anyio
async def test_retry_guard_landed_is_unrecorded_not_adopted(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub(["lost", "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]  # the guard saw it landed: no second POST
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["reason"] == "landed-response-lost"
    assert recs[1]["outcome"] == "ambiguous"
    assert all("review_id" not in r for r in recs)


@pytest.mark.anyio
async def test_submit_error_is_unrecorded(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub([GitHubHTTPError("bad", status_code=422)])
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["reason"].startswith("submit-raised:")
    assert recs[1]["outcome"] == "rejected"
    assert all("review_id" not in r for r in recs)


@pytest.mark.anyio
async def test_response_without_id_is_unrecorded(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub([{"state": "APPROVED"}])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["reason"] == "response-without-id"
    assert recs[1]["outcome"] == "ambiguous"


# --- msg-11044 Obj-13-1: a corrupt outbox stops submitting and appending ---------------------


def _intent_line(attempt: str = "x1") -> str:
    return json.dumps(
        {
            "v": 1,
            "kind": "intent",
            "attempt_id": attempt,
            "pr": "o/r#7",
            "head_sha": _HEAD,
            "event": "APPROVE",
            "at": "2026-12-07T00:00:00Z",
        }
    )


def _submitted_line(attempt: str = "x1", rid: int = 5) -> str:
    return json.dumps(
        {
            "v": 1,
            "kind": "submitted",
            "attempt_id": attempt,
            "review_id": rid,
            "at": "2026-12-07T00:00:01Z",
        }
    )


_CORRUPT = {
    "torn-final-line": _intent_line() + "\n" + _submitted_line()[:25],
    "not-json-in-the-middle": _intent_line() + "\n{not json\n" + _submitted_line() + "\n",
    "unknown-kind": _intent_line() + "\n" + _submitted_line().replace("submitted", "landed") + "\n",
    "duplicate-submitted": _intent_line()
    + "\n"
    + _submitted_line()
    + "\n"
    + _submitted_line(rid=6)
    + "\n",
}


@pytest.mark.anyio
@pytest.mark.parametrize("case", sorted(_CORRUPT))
async def test_corrupt_outbox_blocks_submit(
    case: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ob = _outbox(tmp_path)
    ob.path.parent.mkdir(parents=True)
    ob.path.write_bytes(_CORRUPT[case].encode("ascii"))
    before = ob.path.read_bytes()
    gh = _GitHub(["ok"])
    with caplog.at_level(logging.ERROR), pytest.raises(ReviewOutboxCorruptError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []
    assert ob.path.read_bytes() == before  # no append, no repair
    assert sum("is corrupt" in r.message for r in caplog.records) == 1


@pytest.mark.anyio
async def test_corrupt_outbox_error_logged_once_per_outbox(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ob = _outbox(tmp_path)
    ob.path.parent.mkdir(parents=True)
    ob.path.write_bytes(b"{torn")
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            with pytest.raises(ReviewOutboxCorruptError):
                await _driver(_GitHub(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert sum("is corrupt" in r.message for r in caplog.records) == 1


@pytest.mark.parametrize(
    "data",
    [
        _submitted_line() + "\n",  # terminal record before any intent
        _intent_line() + "\n" + _intent_line() + "\n",  # duplicate intent
        _intent_line() + "\n" + _submitted_line(rid=0) + "\n",  # no usable review id
        "[1]\n",  # not an object
        _intent_line().replace('"v": 1', '"v": 2') + "\n",  # unknown schema version
    ],
)
def test_validate_rejects_malformed_order_and_shape(data: str) -> None:
    with pytest.raises(ReviewOutboxCorruptError):
        validate_lines(data.encode("ascii"))


def test_validate_accepts_well_formed() -> None:
    state = validate_lines((_intent_line() + "\n" + _submitted_line() + "\n").encode())
    assert state.attempts == {"x1": None}
    assert state.unresolved == set()


@pytest.mark.anyio
async def test_append_refuses_after_file_torn_mid_session(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    async with ob.session() as s:
        attempt = s.intent(pr="o/r#7", head_sha=_HEAD, event="APPROVE")
        with ob.path.open("ab") as fh:
            fh.write(b'{"v":1,"kind":"subm')
        before = ob.path.read_bytes()
        with pytest.raises(ReviewOutboxCorruptError):
            s.submitted(attempt, review_id=1)
    assert ob.path.read_bytes() == before


# --- the lock ---------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_locked_outbox_blocks_submit(tmp_path: Path) -> None:
    clock = {"t": 0.0}

    async def tick(s: float) -> None:
        clock["t"] += s

    ob = ReviewOutbox(
        tmp_path / "review-outbox.jsonl",
        lock_timeout_s=5.0,
        sleep=tick,
        monotonic=lambda: clock["t"],
    )
    holder = LedgerLock(ob.lock_path)
    assert holder.acquire({"pid": 0})
    try:
        gh = _GitHub(["ok"])
        with pytest.raises(ReviewOutboxLockedError):
            await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
        assert gh.posts == []
        assert not ob.path.exists()
        assert clock["t"] >= 5.0
    finally:
        holder.release()


@pytest.mark.anyio
async def test_lock_is_held_across_the_post(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    held: list[bool] = []

    class _Probe(_GitHub):
        async def submit_review(self, pr: PrRef, **kw: Any) -> dict[str, Any]:
            other = LedgerLock(ob.lock_path)
            got = other.acquire({"pid": 1})
            if got:
                other.release()
            held.append(not got)
            return await super().submit_review(pr, **kw)

    await _driver(_Probe(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert held == [True]
    # Released afterwards.
    after = LedgerLock(ob.lock_path)
    assert after.acquire({"pid": 2})
    after.release()


# --- PR-gate #668 round 1, objection 1: an unresolved head stays blocked -------------------


async def _leave_dangling_intent(ob: ReviewOutbox, *, pr: str = "o/r#7", head: str = _HEAD) -> None:
    # The state a hard stop between an accepted POST and ``submitted`` leaves behind.
    async with ob.session() as s:
        s.intent(pr=pr, head_sha=head, event="APPROVE")


@pytest.mark.anyio
async def test_unresolved_head_stays_blocked_across_repeated_runs(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    await _leave_dangling_intent(ob)
    gh = _GitHub(["ok", "ok", "ok"])
    for _ in range(3):
        with pytest.raises(UnresolvedOutcomeError):
            await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []  # neither the recovering run nor any later one re-POSTs
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["outcome"] == "ambiguous"


@pytest.mark.anyio
async def test_unresolved_head_stays_blocked_after_recovery_through_other_pr(
    tmp_path: Path,
) -> None:
    ob = _outbox(tmp_path)
    await _leave_dangling_intent(ob)
    other = PrRef(owner="o", repo="r", number=8)
    gh = _GitHub(["ok", "ok"])
    await _driver(gh, ob)._submit_review(other, receipt=_receipt())  # closes PR 7's intent
    assert gh.posts == [ReviewEvent.APPROVE]
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]  # PR 7's head was not POSTed again
    assert _kinds(ob) == ["intent", "unrecorded", "intent", "submitted"]


@pytest.mark.anyio
async def test_unresolved_head_does_not_block_a_new_head(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    await _leave_dangling_intent(ob)
    gh = _GitHub(["ok"])
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt(head="c" * 40))
    assert gh.posts == [ReviewEvent.APPROVE]


@pytest.mark.anyio
async def test_landed_response_lost_blocks_next_run(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub(["lost", "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]


@pytest.mark.anyio
async def test_transport_failure_blocks_next_run(tmp_path: Path) -> None:
    # A POST whose transport failed may still have reached GitHub: ambiguous, not rejected.
    ob = _outbox(tmp_path)
    errors = [GitHubHTTPError("POST /reviews: connection reset") for _ in range(5)]
    gh = _GitHub(errors)
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert recs[-1]["kind"] == "unrecorded" and recs[-1]["outcome"] == "ambiguous"
    posts = len(gh.posts)
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(_GitHub(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert len(gh.posts) == posts


@pytest.mark.anyio
async def test_server_error_blocks_next_run(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub([GitHubHTTPError("bad gateway", status_code=502) for _ in range(5)])
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert _records(ob)[-1]["outcome"] == "ambiguous"
    nxt = _GitHub(["ok"])
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
    assert nxt.posts == []


@pytest.mark.anyio
async def test_rejected_post_does_not_block_next_run(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    with pytest.raises(GitHubHTTPError):
        await _driver(_GitHub([GitHubHTTPError("bad", status_code=422)]), ob)._submit_review(
            _PR, receipt=_receipt()
        )
    gh = _GitHub(["ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE]
    assert _kinds(ob) == ["intent", "unrecorded", "intent", "submitted"]


# --- PR #668 round 2: a later rejection must not clear an earlier ambiguous POST ----------------


def _reset() -> GitHubHTTPError:
    # Raised with nothing added to ``reviews``: the guard cannot see the review yet, exactly as
    # when the lost-response POST landed but GitHub's review list does not show it.
    return GitHubHTTPError("POST /reviews (review): connection reset")


def _own() -> GitHubHTTPError:
    return GitHubHTTPError("Can not approve your own pull request", status_code=422)


@pytest.mark.anyio
async def test_ambiguous_post_then_terminal_rejection_stays_blocked(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub([_reset(), GitHubHTTPError("Unprocessable Entity", status_code=422)])
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert len(gh.posts) == 2  # the guard answered NOT_LANDED, so the retry POSTed
    recs = _records(ob)
    # The ambiguous first POST closes its attempt before the retry gets its own intent.
    assert [r["kind"] for r in recs] == ["intent", "unrecorded", "intent", "unrecorded"]
    assert recs[1]["reason"] == "ambiguous-post-before-retry"
    assert recs[1]["outcome"] == "ambiguous" and recs[-1]["outcome"] == "ambiguous"
    for _ in range(2):
        nxt = _GitHub(["ok"])
        with pytest.raises(UnresolvedOutcomeError):
            await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
        assert nxt.posts == []


@pytest.mark.anyio
async def test_ambiguous_post_then_rejected_fallback_stays_blocked(tmp_path: Path) -> None:
    ob = _outbox(tmp_path)
    gh = _GitHub([_reset(), _own(), GitHubHTTPError("Unprocessable Entity", status_code=422)])
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE, ReviewEvent.APPROVE, ReviewEvent.COMMENT]
    recs = _records(ob)
    # first POST (ambiguous) → retry under its own intent (own-PR 422) → COMMENT fallback.
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"] * 3
    first, closed, retry, retry_closed, fallback, last = recs
    assert closed["attempt_id"] == first["attempt_id"]
    assert closed["outcome"] == "ambiguous"
    assert closed["reason"] == "ambiguous-post-before-retry"
    assert retry_closed["attempt_id"] == retry["attempt_id"]
    assert retry_closed["reason"] == "ambiguous-post-before-fallback"
    assert fallback["event"] == "COMMENT" and last["outcome"] == "ambiguous"
    nxt = _GitHub(["ok"])
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
    assert nxt.posts == []


@pytest.mark.anyio
async def test_ambiguous_post_then_recorded_fallback_keeps_head_blocked(tmp_path: Path) -> None:
    # The fallback's own review id is recorded, but the first attempt's POST may also have
    # landed: that stays on record as ambiguous, so the head is not POSTed again.
    ob = _outbox(tmp_path)
    gh = _GitHub([_reset(), _own(), "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert _kinds(ob) == ["intent", "unrecorded", "intent", "unrecorded", "intent", "submitted"]
    assert _records(ob)[1]["outcome"] == "ambiguous"
    assert _records(ob)[3]["outcome"] == "ambiguous"
    nxt = _GitHub(["ok"])
    with pytest.raises(UnresolvedOutcomeError):
        await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
    assert nxt.posts == []


@pytest.mark.anyio
async def test_rejected_post_then_rejected_fallback_does_not_block(tmp_path: Path) -> None:
    # Every POST definitely rejected: the fallback path still supersedes, and nothing blocks.
    ob = _outbox(tmp_path)
    gh = _GitHub([_own(), GitHubHTTPError("Unprocessable Entity", status_code=422)])
    with pytest.raises(GitHubHTTPError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "superseded", "intent", "unrecorded"]
    assert recs[-1]["outcome"] == "rejected"
    nxt = _GitHub(["ok"])
    await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
    assert nxt.posts == [ReviewEvent.APPROVE]


def _unrecorded_line(outcome: str = "ambiguous", head: str = _HEAD) -> str:
    return json.dumps(
        {
            "v": 1,
            "kind": "unrecorded",
            "attempt_id": "x1",
            "pr": "o/r#7",
            "head_sha": head,
            "reason": "r",
            "outcome": outcome,
            "at": "2026-12-07T00:00:01Z",
        }
    )


@pytest.mark.parametrize(
    "line",
    [
        _unrecorded_line(outcome="maybe"),
        _unrecorded_line(head="b" * 40),  # does not match its intent
        _unrecorded_line()
        .replace(',"outcome": "ambiguous"', "")
        .replace(', "outcome": "ambiguous"', ""),
    ],
)
def test_validate_rejects_bad_unrecorded(line: str) -> None:
    with pytest.raises(ReviewOutboxCorruptError):
        validate_lines((_intent_line() + "\n" + line + "\n").encode("ascii"))


def test_validate_reports_ambiguous_heads_only() -> None:
    amb = validate_lines((_intent_line() + "\n" + _unrecorded_line() + "\n").encode())
    assert amb.unresolved == {("o/r#7", _HEAD)}
    rej = validate_lines((_intent_line() + "\n" + _unrecorded_line("rejected") + "\n").encode())
    assert rej.unresolved == set()


# --- PR-gate #668 round 1, objection 2: the outbox's directory entries are durable -----------


@pytest.mark.anyio
async def test_session_syncs_file_and_directories_before_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ob = _outbox(tmp_path)
    events: list[Any] = []
    real = outbox_mod.fsync_directory

    def spy(path: Path) -> None:
        real(path)
        events.append(("dirsync", Path(path), ob.path.exists()))

    monkeypatch.setattr(outbox_mod, "fsync_directory", spy)

    class _Peek(_GitHub):
        async def submit_review(self, pr: PrRef, **kw: Any) -> dict[str, Any]:
            events.append("post")
            return await super().submit_review(pr, **kw)

    await _driver(_Peek(["ok"]), ob)._submit_review(_PR, receipt=_receipt())
    assert events == [
        ("dirsync", tmp_path / "pr-gate", True),  # the file's entry, after the file exists
        ("dirsync", tmp_path, True),  # the new pr-gate directory's entry
        "post",
    ]


@pytest.mark.anyio
async def test_missing_durable_root_blocks_submit(tmp_path: Path) -> None:
    root = tmp_path / "data"
    ob = ReviewOutbox(root / "pr-gate" / "review-outbox.jsonl", durable_root=root, sleep=_no_sleep)
    gh = _GitHub(["ok"])
    with pytest.raises(ReviewOutboxError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []
    assert not ob.path.exists()


@pytest.mark.anyio
async def test_directory_sync_failure_blocks_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ob = _outbox(tmp_path)

    def boom(path: Path) -> None:
        raise ReviewOutboxError(f"cannot sync directory {path}")

    monkeypatch.setattr(outbox_mod, "fsync_directory", boom)
    gh = _GitHub(["ok"])
    with pytest.raises(ReviewOutboxError):
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == []
    assert _kinds(ob) == []  # no intent either


def test_fsync_directory_on_this_platform(tmp_path: Path) -> None:
    outbox_mod.fsync_directory(tmp_path)  # does not raise on a real directory
    with pytest.raises(ReviewOutboxError):
        outbox_mod.fsync_directory(tmp_path / "missing")


def test_durable_root_must_be_an_ancestor(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ReviewOutbox(tmp_path / "a" / "o.jsonl", durable_root=tmp_path / "b")


# --- PR #668 round 3: a successful retry must not erase an earlier ambiguous POST ---------------


@pytest.mark.anyio
async def test_ambiguous_post_then_successful_retry_stays_blocked(tmp_path: Path) -> None:
    # Lost response → the guard cannot see the review yet (NOT_LANDED) → the retry succeeds.
    ob = _outbox(tmp_path)
    gh = _GitHub([_reset(), "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert gh.posts == [ReviewEvent.APPROVE, ReviewEvent.APPROVE]
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded", "intent", "submitted"]
    first, closed, retry, done = recs
    assert closed["attempt_id"] == first["attempt_id"]
    assert closed["outcome"] == "ambiguous"
    assert closed["reason"] == "ambiguous-post-before-retry"
    # The retry's id is recorded under its own intent, written before the retry POST.
    assert retry["attempt_id"] != first["attempt_id"]
    assert done["attempt_id"] == retry["attempt_id"] and isinstance(done["review_id"], int)
    for _ in range(2):
        nxt = _GitHub(["ok"])
        with pytest.raises(UnresolvedOutcomeError):
            await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
        assert nxt.posts == []


@pytest.mark.anyio
async def test_retry_after_definite_rejection_stays_one_attempt(tmp_path: Path) -> None:
    # A 429 created no review: the retry stays in the same attempt and the head is not blocked.
    ob = _outbox(tmp_path)
    gh = _GitHub([GitHubHTTPError("rate limited", status_code=429), "ok"])
    await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert len(gh.posts) == 2
    assert _kinds(ob) == ["intent", "submitted"]


# --- row 18: the retry check answers UNKNOWN, or reading the reviews fails ------------------
#
# ``landed()`` answers UNKNOWN for a ``None`` head
# (tests/test_github_reviews.py::test_landed_returns_unknown_when_head_sha_is_none), which a
# scripted review list cannot produce here, so these tests inject the guard's answer. What they
# pin is the driver's handling of it: the original error is re-raised, and the attempt is closed
# with the outcome of the POSTs made so far (``_AttemptRecorder._outcome``).


def _scripted_guard(
    driver: NaysayerPrReviewDriver, answers: list[LandedState], monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    calls: list[str] = []

    async def guard(pr: PrRef, *, head_sha: str) -> LandedState:
        calls.append(head_sha)
        return answers.pop(0)

    monkeypatch.setattr(driver, "_retry_guard", guard)
    return calls


@pytest.mark.anyio
async def test_server_error_then_unknown_guard_is_ambiguous_and_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A 5xx may have created the review; UNKNOWN fails closed without a retry.
    ob = _outbox(tmp_path)
    gh = _GitHub([GitHubHTTPError("bad gateway", status_code=502)])
    drv = _driver(gh, ob)
    calls = _scripted_guard(drv, [LandedState.UNKNOWN], monkeypatch)
    with pytest.raises(GitHubHTTPError) as err:
        await drv._submit_review(_PR, receipt=_receipt())
    assert err.value.status_code == 502
    assert calls == [_HEAD] and len(gh.posts) == 1
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["attempt_id"] == recs[0]["attempt_id"]
    assert recs[1]["outcome"] == "ambiguous"
    assert not any("review_id" in r for r in recs)
    for _ in range(2):
        nxt = _GitHub(["ok"])
        with pytest.raises(UnresolvedOutcomeError):
            await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
        assert nxt.posts == []


@pytest.mark.anyio
async def test_rate_limit_then_guard_read_failure_is_rejected_and_does_not_block(
    tmp_path: Path,
) -> None:
    # A 429 created no review; the guard's read then fails, so the run stops without a retry.
    ob = _outbox(tmp_path)

    class _ReadFails(_GitHub):
        async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
            raise GitHubHTTPError("GET /reviews: bad gateway", status_code=502)

    gh = _ReadFails([GitHubHTTPError("rate limited", status_code=429)])
    with pytest.raises(GitHubHTTPError) as err:
        await _driver(gh, ob)._submit_review(_PR, receipt=_receipt())
    assert err.value.status_code == 502
    assert len(gh.posts) == 1
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded"]
    assert recs[1]["outcome"] == "rejected"
    nxt = _GitHub(["ok"])
    await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
    assert nxt.posts == [ReviewEvent.APPROVE]
    assert _kinds(ob)[-2:] == ["intent", "submitted"]


@pytest.mark.anyio
async def test_ambiguous_post_then_rate_limited_retry_then_unknown_stays_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Lost response → NOT_LANDED → the retry gets a 429 → UNKNOWN. The 429 answers only the
    # retry; it must not clear the first POST's ambiguity.
    ob = _outbox(tmp_path)
    gh = _GitHub([_reset(), GitHubHTTPError("rate limited", status_code=429)])
    drv = _driver(gh, ob)
    calls = _scripted_guard(drv, [LandedState.NOT_LANDED, LandedState.UNKNOWN], monkeypatch)
    with pytest.raises(GitHubHTTPError) as err:
        await drv._submit_review(_PR, receipt=_receipt())
    assert err.value.status_code == 429
    assert len(calls) == 2 and len(gh.posts) == 2
    recs = _records(ob)
    assert [r["kind"] for r in recs] == ["intent", "unrecorded", "intent", "unrecorded"]
    first, closed, retry, last = recs
    assert closed["attempt_id"] == first["attempt_id"]
    assert closed["outcome"] == "ambiguous"
    assert closed["reason"] == "ambiguous-post-before-retry"
    assert last["attempt_id"] == retry["attempt_id"] != first["attempt_id"]
    assert last["outcome"] == "ambiguous"
    for _ in range(2):
        nxt = _GitHub(["ok"])
        with pytest.raises(UnresolvedOutcomeError):
            await _driver(nxt, ob)._submit_review(_PR, receipt=_receipt())
        assert nxt.posts == []
