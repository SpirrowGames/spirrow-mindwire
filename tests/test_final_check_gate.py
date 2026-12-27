"""The final check wired into the PR gate (T-pr-gate-cap-final-closure-check v2..v10).

A fake GitHub that turns each submitted review into a review on the PR (so the next run reads
the markers the last one wrote), a fake Lexora, and a real review outbox on disk.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.github.client import (
    CiState,
    CiStatus,
    CompareFacts,
    GitHubHTTPError,
    PrRef,
    PrResolution,
    PrState,
    ReviewEvent,
    ReviewInfo,
)
from spirrow_mindwire.lexora.client import ChatCompletion, ChatMessage, LexoraHTTPError
from spirrow_mindwire.naysayer import final_check as fc
from spirrow_mindwire.naysayer import pr_review as pr_review_mod
from spirrow_mindwire.naysayer.final_check_material import FINAL_CHECK_INSTRUCTIONS
from spirrow_mindwire.naysayer.final_check_store import FinalCheckStore
from spirrow_mindwire.naysayer.pr_review import NaysayerPrReviewDriver
from spirrow_mindwire.naysayer.principles import (
    CODEX_BACKEND,
    NAYSAYER_MODEL_TIER,
    TIER_ALLOWED_BACKENDS,
)
from spirrow_mindwire.naysayer.review_outbox import ReviewOutbox
from spirrow_mindwire.stall_ledger.lock import LedgerLock

pytestmark = pytest.mark.anyio

GATE = "spirrowgames-ops"
L = "1" * 40
H = "2" * 40
M = "3" * 40
M2 = "4" * 40
BASE = "develop"
CAP = 6

_OBJ_BLOCK = (
    "Critique.\n\n<details><summary>objections</summary>\n\n<!-- mindwire:objections v1 -->\n"
    "```json\n"
    + json.dumps(
        [
            {
                "class": "correctness",
                "where": "a.py:1",
                "evidence": "x is wrong",
                "fix_min": "set x to 3",
                "fix_cut": "",
                "fix_weight": "small",
            }
        ]
    )
    + "\n```\n\n</details>\n\nVERDICT: REQUEST_CHANGES"
)


def _plain_diff(path: str, before: str, after: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n"
        f"+++ b/{path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"
    )


class _GitHub:
    def __init__(self, *, l_state: str = "CHANGES_REQUESTED", now_base: str = M) -> None:
        self.ci = CiStatus(CiState.SUCCESS, H, [])
        self.reviews: list[ReviewInfo] = []
        for i in range(CAP):
            commit = L if i == CAP - 1 else f"{i:040d}"
            state = l_state if i == CAP - 1 else "CHANGES_REQUESTED"
            self.reviews.append(
                ReviewInfo(
                    GATE,
                    state,
                    commit,
                    f"2026-12-0{i + 1}T00:00:00Z",
                    review_id=str(10 + i),
                    body=_OBJ_BLOCK,
                )
            )
        self.submitted: list[tuple[ReviewEvent, str]] = []
        self.lock_path: Path | None = None
        self.read_locked: list[bool] = []
        self.facts = {
            (BASE, L): CompareFacts(
                status="ahead", merge_base_sha=M, paths=("a.py",), complete=True
            ),
            (BASE, H): CompareFacts(
                status="ahead", merge_base_sha=now_base, paths=("a.py",), complete=True
            ),
            (L, H): CompareFacts(status="ahead", merge_base_sha=L, paths=("a.py",), complete=True),
        }
        self.files = {("a.py", M): "x = 1\n", ("a.py", L): "x = 2\n", ("a.py", H): "x = 3\n"}
        self.pr_body = "## Gate objections round 6\nObj-6-1: 採用=min — set x to 3\n"
        self.statuses: dict[tuple[str, str], str] = {}
        self.binary = False

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus:
        return self.ci

    async def fetch_pr_reviews(self, pr: PrRef) -> list[ReviewInfo]:
        return list(self.reviews)

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        if self.lock_path is not None:  # round 1 B2: is the per-PR lock held during the read?
            probe = LedgerLock(self.lock_path)
            got = probe.acquire({"probe": True})
            if got:
                probe.release({"released": True})
            self.read_locked.append(not got)
        return list(self.reviews)

    async def fetch_pr_base_and_head(self, pr: PrRef) -> tuple[str, str]:
        return BASE, self.ci.head_sha or ""

    async def fetch_compare_status(self, owner: str, repo: str, base: str, head: str) -> str:
        return self.statuses.get((base, head), "ahead")

    async def fetch_compare_facts(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> CompareFacts:
        try:
            return self.facts[(base_ref, head_sha)]
        except KeyError:
            raise GitHubHTTPError("not configured", status_code=404) from None

    async def fetch_compare_diff(self, owner: str, repo: str, base_ref: str, head: str) -> str:
        diff = _plain_diff("a.py", "x = 1", "x = 2" if head == L else "x = 3")
        if self.binary:  # Latchkey#19's shape: one path binary in both PR diffs
            diff += (
                "diff --git a/m.uasset b/m.uasset\nindex 1..2 100644\n"
                "Binary files a/m.uasset and b/m.uasset differ\n"
            )
        return diff

    async def fetch_file_at(self, pr: PrRef, *, path: str, ref: str) -> str | None:
        return self.files.get((path, ref))

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        return PrState(ref=pr, resolution=PrResolution.OPEN, body=self.pr_body)

    async def submit_review(
        self, pr: PrRef, *, event: ReviewEvent, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        self.submitted.append((event, body))
        rid = 100 + len(self.submitted)
        state = {"APPROVE": "APPROVED", "COMMENT": "COMMENTED"}.get(event.value, event.value)
        self.reviews.append(
            ReviewInfo(
                GATE,
                state,
                commit_id,
                f"2026-12-2{len(self.submitted)}T00:00:00Z",
                review_id=str(rid),
                body=body,
            )
        )
        return {"id": rid, "state": state}

    async def probe_identity(self) -> int:
        return 200


class _Lexora:
    def __init__(self, content: str | Exception) -> None:
        self.content = content
        self.calls: list[tuple[str, list[ChatMessage]]] = []

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        trace_id: str | None = None,
        n3_routed: bool = False,
    ) -> ChatCompletion:
        self.calls.append((model, messages))
        if isinstance(self.content, Exception):
            raise self.content
        return ChatCompletion(
            content=self.content, reasoning_content="", finish_reason="stop", model="m", usage={}
        )

    async def health(self) -> dict[str, Any]:
        return {}

    async def aclose(self) -> None:
        return None


def _approve_answer() -> str:
    hunk = {"ref": "H1", "fixes": ["Obj-6-1"], "extra_behavior": "none",
            "weakens_verification": False, "lines": "x = 3"}  # fmt: skip
    item = {"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1"]}
    return json.dumps({"items": [item], "hunks": [hunk], "regressions": []})


async def _no_rows(_trace_id: str) -> list[dict[str, Any]]:
    return []


class _Record:
    def __init__(self, backend: str) -> None:
        self.backend = backend


def _outbox(
    tmp_path: Path, *, l_recorded: bool = True, event: str = "REQUEST_CHANGES"
) -> ReviewOutbox:
    (tmp_path / "pr-gate").mkdir(exist_ok=True)
    path = tmp_path / "pr-gate" / "review-outbox.jsonl"
    if l_recorded:
        lines = [
            {"v": 1, "kind": "intent", "attempt_id": "a1", "pr": "o/r#7", "head_sha": L,
             "event": event, "at": "2026-12-06T00:00:00Z"},
            {"v": 1, "kind": "submitted", "attempt_id": "a1", "review_id": 15,
             "at": "2026-12-06T00:00:01Z"},
        ]  # fmt: skip
        path.write_bytes(b"".join(json.dumps(x).encode() + b"\n" for x in lines))
    return ReviewOutbox(path, durable_root=tmp_path)


def _driver(
    github: _GitHub, lexora: _Lexora, outbox: ReviewOutbox, *, final_check: bool = True
) -> NaysayerPrReviewDriver:
    return NaysayerPrReviewDriver(
        lexora=lexora,
        github=github,  # type: ignore[arg-type]
        max_review_rounds=CAP,
        review_login=GATE,
        review_outbox=outbox,
        final_check=final_check,
        turn_rows=_no_rows,
    )


@pytest.fixture
def codex_backend(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    backend = [CODEX_BACKEND]

    async def fake_attest(**_kw: Any) -> _Record:
        return _Record(backend[0])

    monkeypatch.setattr(pr_review_mod, "attest_turn", fake_attest)
    return backend


async def _post(_body: str) -> str:
    return "msg-0"


def _pr() -> PrRef:
    return PrRef("o", "r", 7)


async def test_cap_hit_new_head_runs_final_check_and_approves(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    gh, lx, outbox = _GitHub(), _Lexora(_approve_answer()), _outbox(tmp_path)
    gh.lock_path = FinalCheckStore(outbox, pr_lock_timeout_s=1.0).pr_lock_path("o/r#7")
    driver = _driver(gh, lx, outbox)
    outcome = await driver.review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.APPROVE
    assert len(lx.calls) == 1 and lx.calls[0][0] == NAYSAYER_MODEL_TIER
    assert "Obj-6-1" in lx.calls[0][1][1].content and "x = 3" in lx.calls[0][1][1].content
    assert gh.submitted[-1][0] is ReviewEvent.APPROVE
    markers = fc.trusted_fc_markers(gh.reviews, gate_login=GATE)
    assert [(m.kind, m.state) for m in markers] == [(fc.FcKind.APPROVE, fc.FcState.APPROVED)]
    assert outcome.principles_version is not None
    # Same head again: restored without a call or a post (v5 §2 #3).
    again = await driver.review(_pr(), post_critique=_post)
    assert again.verdict is ReviewEvent.APPROVE and len(lx.calls) == 1
    assert len(gh.submitted) == 1 and again.principles_version is None
    assert gh.read_locked == [True, True]  # one snapshot per visit, under the per-PR lock


async def test_l_not_in_outbox_keeps_legacy_cap_escalation(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    outcome = await _driver(gh, lx, _outbox(tmp_path, l_recorded=False)).review(
        _pr(), post_critique=_post
    )
    assert outcome.rounds_capped and lx.calls == []
    assert gh.submitted[-1][1].startswith(fc.LEGACY_CAP_PREFIX)


async def test_disabled_keeps_legacy_cap_escalation(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    await _driver(gh, lx, _outbox(tmp_path), final_check=False).review(_pr(), post_critique=_post)
    assert lx.calls == [] and gh.submitted[-1][1].startswith(fc.LEGACY_CAP_PREFIX)


async def test_base_moved_goes_human_without_model(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    gh, lx = _GitHub(now_base=M2), _Lexora(_approve_answer())
    gh.statuses[(M, M2)] = "diverged"  # the old merge-base is not an ancestor of the new one
    driver = _driver(gh, lx, _outbox(tmp_path))
    outcome = await driver.review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.COMMENT and lx.calls == []
    body = gh.submitted[-1][1]
    assert fc.R_BASE_MOVED in body and "TIER-C: dispute" in body
    markers = fc.trusted_fc_markers(gh.reviews, gate_login=GATE)
    assert [m.kind for m in markers] == [fc.FcKind.HUMAN]
    # Next visit: decided and delivered → nothing posted, nothing called.
    await driver.review(_pr(), post_critique=_post)
    assert len(gh.submitted) == 1 and lx.calls == []


async def test_non_codex_backend_goes_human(tmp_path: Path, codex_backend: list[str]) -> None:
    codex_backend[0] = "claude"
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert gh.submitted[-1][0] is ReviewEvent.COMMENT
    assert fc.R_BACKEND_UNVERIFIED in gh.submitted[-1][1]


async def test_lexora_502_is_model_unavailable(tmp_path: Path, codex_backend: list[str]) -> None:
    gh, lx = _GitHub(), _Lexora(LexoraHTTPError("bad gateway", status_code=502))
    await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert len(lx.calls) == 1 and fc.R_MODEL_UNAVAILABLE in gh.submitted[-1][1]


async def test_last_verdict_approve_goes_human(tmp_path: Path, codex_backend: list[str]) -> None:
    gh, lx = _GitHub(l_state="APPROVED"), _Lexora(_approve_answer())
    await _driver(gh, lx, _outbox(tmp_path, event="APPROVE")).review(_pr(), post_critique=_post)
    assert lx.calls == [] and fc.R_CHANGED_AFTER_APPROVE in gh.submitted[-1][1]


async def test_unchanged_head_after_rc_holds_without_claim(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    gh.ci = CiStatus(CiState.SUCCESS, L, [])
    store_outbox = _outbox(tmp_path)
    outcome = await _driver(gh, lx, store_outbox).review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.COMMENT and lx.calls == []
    body = gh.submitted[-1][1]
    assert not body.startswith(fc.LEGACY_CAP_PREFIX)
    assert fc.trusted_fc_markers(gh.reviews, gate_login=GATE) == []
    sidecar = store_outbox.path.with_name(store_outbox.path.name + fc.SIDECAR_SUFFIX)
    assert not sidecar.exists()


async def test_below_cap_runs_normal_review(tmp_path: Path, codex_backend: list[str]) -> None:
    gh = _GitHub()
    gh.reviews = gh.reviews[:2]
    lx = _Lexora("fine\n\nVERDICT: APPROVE")
    outbox = _outbox(tmp_path)
    await _driver(gh, lx, outbox).review(_pr(), post_critique=_post)
    assert lx.calls and all(
        msgs[0].content != FINAL_CHECK_INSTRUCTIONS for _model, msgs in lx.calls
    )
    assert not outbox.path.with_name(outbox.path.name + fc.SIDECAR_SUFFIX).exists()


def test_naysayer_tier_allows_only_codex() -> None:
    """v4 §5: the final check compares the backend to CODEX_BACKEND; the tier list must agree."""
    assert TIER_ALLOWED_BACKENDS[NAYSAYER_MODEL_TIER] == frozenset({CODEX_BACKEND})


async def test_advanced_base_without_conflict_reaches_the_model(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    """v13 §1: the merge-base moved forward and did not touch a.py, so L's change carries over
    and the delta is judged; the card names the move."""
    gh, lx = _GitHub(now_base=M2), _Lexora(_approve_answer())
    gh.files[("a.py", M2)] = "x = 1\n"
    outcome = await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert len(lx.calls) == 1
    assert outcome.verdict is ReviewEvent.APPROVE
    card = gh.submitted[-1][1]
    assert f"{M[:12]} -> {M2[:12]}" in card
    assert "instructions=" in card and "total=" in card and "(n=1)" in card


async def test_advanced_base_clean_same_file_carry_judges_only_the_pr_edit(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    """PR #773 round 1 B1: the base and the PR edit different lines of one file, the carry is
    clean, and the model sees the PR's new edit but never the base-only edit as a change."""
    gh, lx = _GitHub(now_base=M2), _Lexora(_approve_answer())
    rows = ["x = 1", "k1 = 0", "k2 = 0", "mid = 0", "k3 = 0", "k4 = 0", "base_only = 0"]

    def text(**changed: str) -> str:
        return "".join(f"{changed.get(str(i), r)}\n" for i, r in enumerate(rows))

    gh.files = {
        ("a.py", M): text(),
        ("a.py", L): text(**{"0": "x = 2"}),
        ("a.py", M2): text(**{"6": "base_only = 1"}),
        ("a.py", H): text(**{"0": "x = 3", "3": "pr_new = 1", "6": "base_only = 1"}),
    }
    outcome = await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.APPROVE and len(lx.calls) == 1
    changed = [
        ln
        for ln in lx.calls[0][1][1].content.splitlines()
        if ln[:1] in "+-" and not ln.startswith(("+++", "---"))
    ]
    assert "-x = 2" in changed and "+x = 3" in changed
    assert "-mid = 0" in changed and "+pr_new = 1" in changed
    assert not any("base_only" in ln for ln in changed)


async def test_over_budget_refusal_card_carries_prompt_bytes(
    tmp_path: Path, codex_backend: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #773 round 1 B2: an over-budget refusal still tells the human which part was big."""
    import spirrow_mindwire.naysayer.final_check_material as fcm

    monkeypatch.setattr(fcm, "FINAL_CHECK_PROMPT_MAX_BYTES", 10)
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    outcome = await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.COMMENT and lx.calls == []
    card = gh.submitted[-1][1]
    assert fc.R_PROMPT_OVER_BUDGET in card
    assert "instructions=" in card and "hunks=" in card and "max=10" in card


async def test_advanced_base_with_conflict_goes_human(
    tmp_path: Path, codex_backend: list[str]
) -> None:
    """magickit#197's shape: base and L edit the same lines, the 3-way carry conflicts, and the
    card says so instead of base_moved."""
    gh, lx = _GitHub(now_base=M2), _Lexora(_approve_answer())
    gh.files[("a.py", M2)] = "x = 9\n"
    outcome = await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.COMMENT and lx.calls == []
    body = gh.submitted[-1][1]
    assert fc.R_DELTA_UNREADABLE in body and "patch-does-not-apply (a.py)" in body


async def test_binary_on_both_sides_goes_human(tmp_path: Path, codex_backend: list[str]) -> None:
    """Latchkey#19's shape: a path binary in both PR diffs never reaches the prompt."""
    gh, lx = _GitHub(), _Lexora(_approve_answer())
    gh.binary = True
    outcome = await _driver(gh, lx, _outbox(tmp_path)).review(_pr(), post_critique=_post)
    assert outcome.verdict is ReviewEvent.COMMENT and lx.calls == []
    body = gh.submitted[-1][1]
    assert fc.R_DELTA_UNREADABLE in body and "m.uasset" in body
