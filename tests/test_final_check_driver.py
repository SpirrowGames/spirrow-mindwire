"""Orchestration of the post-cap final check (T-pr-gate-cap-final-closure-check v2..v10)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.github.client import ReviewInfo
from spirrow_mindwire.naysayer import final_check as fc
from spirrow_mindwire.naysayer.final_check_driver import (
    Entry,
    FinalCheckPorts,
    HeadCi,
    ModelReply,
    ModelUnavailableError,
    Prepared,
    Refused,
    human_body,
    run_final_check,
)
from spirrow_mindwire.naysayer.final_check_store import FinalCheckStore
from spirrow_mindwire.naysayer.review_outbox import ReviewOutbox

pytestmark = pytest.mark.anyio

PR = "o/r#7"
H = "a" * 40
H2 = "b" * 40
GATE = "gate-bot"
OBJ = fc.OpenObjection("Obj-6-1", fix_min="do x", fix_cut="")


async def _no_sleep(_s: float) -> None:
    return None


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


def _store(tmp_path: Path) -> FinalCheckStore:
    (tmp_path / "pr-gate").mkdir(exist_ok=True)
    outbox = ReviewOutbox(
        tmp_path / "pr-gate" / "review-outbox.jsonl",
        durable_root=tmp_path,
        sleep=_no_sleep,
        monotonic=_Clock(),
        lock_timeout_s=3.0,
    )
    return FinalCheckStore(outbox, pr_lock_timeout_s=3.0, sleep=_no_sleep, monotonic=_Clock())


def _approve_json() -> str:
    hunk = {"ref": "H1", "fixes": ["Obj-6-1"], "extra_behavior": "none",
            "weakens_verification": False, "lines": "x"}  # fmt: skip
    item = {"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1"]}
    return json.dumps({"items": [item], "hunks": [hunk], "regressions": []})


class _World:
    """Fake GitHub + model. ``post`` turns a body into a review the way the gate would."""

    def __init__(self) -> None:
        self.reviews: list[ReviewInfo] = []
        self.posts: list[tuple[str, str]] = []
        self.model_calls = 0
        self.reply: ModelReply | Exception = ModelReply(_approve_json(), "codex")
        self.material: Prepared | Refused = Prepared("sys", "prompt", [OBJ], ["H1"], {"L": "l"})
        self.now = HeadCi(H, True)
        self.fail_post = False
        self.entry_value = Entry(True, None)

    async def fetch(self) -> list[ReviewInfo]:
        return list(self.reviews)

    async def prepare(self) -> Prepared | Refused:
        return self.material

    async def entry(self, _reviews: Any) -> Entry:
        return self.entry_value

    async def call(self, _system: str, _prompt: str) -> ModelReply:
        self.model_calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def recheck(self) -> HeadCi:
        return self.now

    async def post(self, outcome: str, body: str) -> None:
        if self.fail_post:
            raise RuntimeError("post failed")
        self.posts.append((outcome, body))
        event = "APPROVE" if outcome == fc.OUTCOME_APPROVE else "COMMENT"
        state = "APPROVED" if outcome == fc.OUTCOME_APPROVE else "COMMENTED"
        full = f"{body}\n\n<!-- mindwire:verdict head_sha={H} event={event} -->"
        self.reviews.append(
            ReviewInfo(GATE, state, H, None, review_id=str(len(self.reviews) + 100), body=full)
        )

    def ports(self) -> FinalCheckPorts:
        return FinalCheckPorts(
            self.fetch, self.prepare, self.call, self.recheck, self.post, self.entry
        )


async def _run(
    store: FinalCheckStore,
    w: _World,
    *,
    cap_hit: bool = True,
    latest: str | None = None,
    head: str = H,
    ci: bool = True,
) -> Any:
    w.entry_value = Entry(cap_hit, latest)
    return await run_final_check(
        pr=PR,
        pr_slug=PR,
        head_sha=head,
        ci_success=ci,
        gate_login=GATE,
        store=store,
        ports=w.ports(),
    )


async def test_no_claim_without_cap_returns_none(tmp_path: Path) -> None:
    w = _World()
    assert await _run(_store(tmp_path), w, cap_hit=False) is None
    assert w.posts == [] and w.model_calls == 0


async def test_cap_hit_approves_once_and_claim_precedes_call(tmp_path: Path) -> None:
    store = _store(tmp_path)
    w = _World()
    res = await _run(store, w)
    assert res.outcome == fc.OUTCOME_APPROVE and w.model_calls == 1
    assert [o for o, _ in w.posts] == [fc.OUTCOME_APPROVE]
    rec = (await store.read()).for_pr(PR)[0]
    assert rec.result == fc.OUTCOME_APPROVE
    markers = fc.trusted_fc_markers(w.reviews, gate_login=GATE)
    assert markers and markers[0].kind is fc.FcKind.APPROVE and markers[0].claim_id == res.claim_id
    # Next visit on the same head, the final APPROVE the latest verdict: restored, no call.
    again = await _run(store, w, latest=w.reviews[-1].review_id)
    assert again.action == "restore_approval" and w.model_calls == 1 and len(w.posts) == 1


async def test_refused_material_goes_human_without_model(tmp_path: Path) -> None:
    store = _store(tmp_path)
    w = _World()
    w.material = Refused(fc.R_BASE_MOVED)
    res = await _run(store, w)
    assert res.outcome == fc.OUTCOME_HUMAN and res.reasons == (fc.R_BASE_MOVED,)
    assert w.model_calls == 0
    assert "TIER-C: dispute" in w.posts[0][1]
    # A later visit: decided and delivered → revisit only, nothing posted again.
    again = await _run(store, w)
    assert again.action == "revisit_human" and len(w.posts) == 1


async def test_model_unavailable_is_human_no_retry(tmp_path: Path) -> None:
    w = _World()
    w.reply = ModelUnavailableError("502")
    res = await _run(_store(tmp_path), w)
    assert res.reasons == (fc.R_MODEL_UNAVAILABLE,) and w.model_calls == 1


async def test_non_codex_backend_is_human(tmp_path: Path) -> None:
    w = _World()
    w.reply = ModelReply(_approve_json(), "claude")
    res = await _run(_store(tmp_path), w)
    assert res.reasons == (fc.R_BACKEND_UNVERIFIED,)
    assert w.posts[0][0] == fc.OUTCOME_HUMAN


async def test_not_fixed_is_human(tmp_path: Path) -> None:
    w = _World()
    data = json.loads(_approve_json())
    data["items"][0]["status"] = "not_fixed"
    data["items"][0]["hunks"] = []
    data["hunks"][0]["fixes"] = []
    w.reply = ModelReply(json.dumps(data), "codex")
    res = await _run(_store(tmp_path), w)
    assert res.outcome == fc.OUTCOME_HUMAN
    assert all("REQUEST_CHANGES" not in body for _, body in w.posts)


async def test_head_moved_before_post_overrides_to_human(tmp_path: Path) -> None:
    store = _store(tmp_path)
    w = _World()
    w.now = HeadCi(H2, True)
    res = await _run(store, w)
    assert res.reasons == (fc.R_HEAD_MOVED,) and w.posts[0][0] == fc.OUTCOME_HUMAN
    rec = (await store.read()).for_pr(PR)[0]
    assert rec.result == fc.OUTCOME_APPROVE and rec.human_decided


async def test_ci_changed_before_post_overrides_to_human(tmp_path: Path) -> None:
    w = _World()
    w.now = HeadCi(H, False)
    res = await _run(_store(tmp_path), w)
    assert res.reasons == (fc.R_CI_CHANGED,)


async def test_crash_after_claim_is_interrupted_not_rerun(tmp_path: Path) -> None:
    store = _store(tmp_path)
    w = _World()
    w.reply = RuntimeError("killed mid-call")
    with pytest.raises(RuntimeError):
        await _run(store, w)
    w.reply = ModelReply(_approve_json(), "codex")
    res = await _run(store, w)
    assert res.action == "override_human" and res.reasons == (fc.R_FINAL_CHECK_INTERRUPTED,)
    assert w.model_calls == 1


async def test_post_failure_after_human_result_reposts_next_visit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    w = _World()
    w.material = Refused(fc.R_DELTA_UNREADABLE)
    w.fail_post = True
    with pytest.raises(RuntimeError):
        await _run(store, w)
    w.fail_post = False
    res = await _run(store, w)
    assert res.action == "repost_human" and res.reasons == (fc.R_DELTA_UNREADABLE,)
    assert w.model_calls == 0 and len(w.posts) == 1


async def test_legacy_escalation_stops_without_claim(tmp_path: Path) -> None:
    w = _World()
    w.reviews.append(
        ReviewInfo(
            GATE,
            "COMMENTED",
            H,
            None,
            review_id="1",
            body=fc.LEGACY_CAP_PREFIX + "o/r#7 (6 prior verdict reviews >= cap 6). Escalating to "
            "the human (Tier-C) instead of spending another review — x\n\nVERDICT: COMMENT",
        )
    )
    res = await _run(_store(tmp_path), w)
    assert res.action == "revisit_human" and w.model_calls == 0 and w.posts == []


async def test_marker_only_approval_recovers_claim_then_hands_to_human(tmp_path: Path) -> None:
    """Sidecar lost after a dismissed final APPROVE: the claim is re-appended from the marker
    (original head) before the override, and the human COMMENT goes out (round 1 B1)."""
    w = _World()
    store = _store(tmp_path)
    await _run(store, w)
    approved = w.reviews[-1]
    w.reviews[-1] = ReviewInfo(GATE, "DISMISSED", H, None, approved.review_id, approved.body)
    store.sidecar_path.unlink()
    result = await _run(store, w, cap_hit=False, head=H2)
    assert result.action == "override_human" and result.reasons == (fc.R_SPENT,)
    assert w.posts[-1][0] == fc.OUTCOME_HUMAN and w.model_calls == 1
    record = (await store.read()).claims[result.claim_id]
    assert record.head_sha == H and record.override_reason == fc.R_SPENT


def test_human_body_card_cannot_fence_its_own_marker() -> None:
    card = {"regressions": "a\n```\nb", "why": "- ~~~ c"}
    body = human_body(pr_slug=PR, claim_id="0" * 32, reasons=("x",), card=card, head_sha=H)
    footer = f"<!-- mindwire:verdict head_sha={H} event=COMMENT -->"
    rev = ReviewInfo(GATE, "COMMENTED", H, None, "1", f"{body}\n\n{footer}")
    assert len(fc.trusted_fc_markers([rev], gate_login=GATE)) == 1
    assert "- why: - &#126;&#126;&#126; c" in body
