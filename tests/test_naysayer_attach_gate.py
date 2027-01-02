"""PR-gate attachment stage (T-naysayer-reads-the-repo-read-only, PR 1)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.attach_gate import (
    AttachRecord,
    AttachSettings,
    append_review_record,
    attach_stage,
    current_verdicts,
    driver_stage,
)
from spirrow_mindwire.naysayer.gate_input.capacity import flatten_for_lexora
from spirrow_mindwire.naysayer.gather_pr import GatherInput
from spirrow_mindwire.naysayer.principles import build_preamble
from spirrow_mindwire.naysayer.repo_read_verify import load_repo_read_rules


def _base() -> list[ChatMessage]:
    return [
        ChatMessage("system", f"{build_preamble()}\n\nTASK"),
        ChatMessage("user", "Review the diff.\n\n```diff\n+x\n```"),
    ]


def _gathered() -> at.Gathered:
    att = at.Attachment(
        "head",
        "head",
        "src/a.py",
        1,
        2,
        "def f():\n    pass",
        at.Priority.CHANGED_UNIT,
        "review_state",
    )
    return at.Gathered(attachments=[att])


def test_disabled_is_identity() -> None:
    base = _base()
    out = attach_stage(base, enabled=False, pr="o/r#1", head="abc", gathered=_gathered())
    assert out.messages == base
    assert out.record.attach_enabled is False
    assert out.record.attached is False
    assert out.record.reason == "disabled"
    assert out.record.prompt_chars == len(flatten_for_lexora(base))


def test_enabled_attaches_with_rules() -> None:
    base = _base()
    out = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=_gathered())
    rules, _v = load_repo_read_rules()
    assert rules in out.messages[0].content
    assert "src/a.py L1-L2" in out.messages[-1].content
    assert out.record.attached is True
    assert out.record.reason == "attached"
    assert out.record.attachments == 1
    assert json.loads(out.record.to_json())["head"] == "abc"


def test_over_limit_falls_back() -> None:
    base = _base()
    out = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=_gathered(), limit=10)
    assert out.messages == base
    assert out.record.attach_enabled is True
    assert out.record.attached is False
    assert out.record.reason == "over_limit"


def test_no_preamble_falls_back() -> None:
    base = [ChatMessage("system", "no principles"), ChatMessage("user", "u")]
    out = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=_gathered())
    assert out.messages == base
    assert out.record.reason == "no_preamble"


def test_gather_failed_falls_back() -> None:
    base = _base()
    out = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=None)
    assert out.messages == base
    assert out.record.reason == "gather_failed"


def test_footer_line() -> None:
    out = attach_stage(_base(), enabled=False, pr="o/r#1", head="abc", gathered=None)
    line = out.record.footer()
    assert line.startswith("<!-- attach: enabled=no · attached=no · reason=disabled")
    assert line.endswith("-->")


def test_driver_stage_without_gatherer_falls_back() -> None:
    base = _base()
    out = driver_stage(AttachSettings(enabled=True), base, pr="o/r#1", head="abc")
    assert out.messages == base
    assert out.record.reason == "gather_failed"
    off = driver_stage(AttachSettings(), base, pr="o/r#1", head="abc")
    assert off.messages == base
    assert off.record.reason == "disabled"


_INP = GatherInput("", lambda _p: True)


def test_driver_stage_without_input_falls_back() -> None:
    called: list[str] = []

    def gather(pr: str, _head: str, _inp: GatherInput) -> at.Gathered | None:
        called.append(pr)
        return _gathered()

    out = driver_stage(AttachSettings(True, gather), _base(), pr="o/r#1", head="abc")
    assert out.record.reason == "gather_failed"
    assert called == []


def test_driver_stage_gatherer_raises() -> None:
    def boom(_pr: str, _head: str, _inp: GatherInput) -> at.Gathered | None:
        raise RuntimeError("no copy")

    base = _base()
    out = driver_stage(AttachSettings(True, boom), base, pr="o/r#1", head="abc", inp=_INP)
    assert out.messages == base
    assert out.record.reason == "gather_failed"
    ok = driver_stage(
        AttachSettings(True, lambda _p, _h, _i: _gathered()), base, pr="p", head="h", inp=_INP
    )
    assert ok.record.reason == "attached"


def test_driver_stage_gatherer_raises_logs_the_type(caplog: pytest.LogCaptureFixture) -> None:
    def boom(_pr: str, _head: str, _inp: GatherInput) -> at.Gathered | None:
        raise FileNotFoundError("secret/path")

    with caplog.at_level(logging.WARNING):
        driver_stage(AttachSettings(True, boom), _base(), pr="o/r#1", head="abc", inp=_INP)
    assert "gatherer raised: pr=o/r#1 head=abc error=FileNotFoundError" in caplog.text
    assert "secret/path" not in caplog.text


def test_empty_gathering_is_not_attached() -> None:
    base = _base()
    out = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=at.Gathered())
    assert out.messages == base
    assert out.record.attached is False
    assert out.record.reason == "no_spans"
    assert out.record.attachments == 0


def test_full_eviction_is_not_attached() -> None:
    att = at.Attachment(
        "head",
        "head",
        "src/a.py",
        1,
        300,
        "x = 1\n" * 300,
        at.Priority.CHANGED_UNIT,
        "review_state",
    )
    gathered = at.Gathered(attachments=[att])
    base = _base()
    full = attach_stage(base, enabled=True, pr="o/r#1", head="abc", gathered=gathered)
    assert full.record.reason == "attached"
    # A limit the empty block fits but the span does not: fitting evicts the only span.
    out = attach_stage(
        base,
        enabled=True,
        pr="o/r#1",
        head="abc",
        gathered=gathered,
        limit=full.record.prompt_chars - 100,
    )
    assert out.messages == base
    assert out.record.attached is False
    assert out.record.reason == "no_spans"


def _rec(enabled: bool = True) -> AttachRecord:
    return AttachRecord("o/r#1", "abc", enabled, False, "gather_failed", 0, 10)


def _append(path: Path, *, head: str, verdict: str, comment_id: str) -> bool:
    return append_review_record(
        path,
        repo="o/r",
        pr=1,
        head=head,
        verdict=verdict,
        comment_id=comment_id,
        trace_id="t-1",
        record=_rec(),
        backend="codex",
        now=datetime(2027, 1, 1, tzinfo=UTC),
    )


def _last_for(path: Path, repo: str, pr: int, head: str) -> dict[str, object]:
    rows: list[dict[str, object]] = [
        json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()
    ]
    keyed = [r for r in rows if (r["repo"], r["pr"], r["head"]) == (repo, pr, head)]
    return keyed[-1]


def test_attempt_without_verdict_writes_no_line(tmp_path: Path) -> None:
    # An attempt that ends without a verdict only goes through driver_stage (the diagnostic
    # log); the counting file is never touched.
    path = tmp_path / "state" / "attach-reviews.jsonl"
    settings = AttachSettings(enabled=True, gatherer=None, reviews_path=path)
    driver_stage(settings, _base(), pr="o/r#1", head="abc")
    assert not path.exists()


def test_failed_rerun_keeps_earlier_line_last(tmp_path: Path) -> None:
    path = tmp_path / "state" / "attach-reviews.jsonl"
    assert _append(path, head="abc", verdict="APPROVE", comment_id="msg-1")
    # The rerun on the same head fails before posting: no append happens, so the earlier
    # verdict stays the last line for the key. Another head's line does not disturb it.
    assert _append(path, head="def", verdict="REQUEST_CHANGES", comment_id="msg-2")
    last = _last_for(path, "o/r", 1, "abc")
    assert last["verdict"] == "APPROVE"
    assert last["comment_id"] == "msg-1"
    assert last["backend"] == "codex"
    assert last["attach_enabled"] is True
    assert last["at"] == "2027-01-01T00:00:00+00:00"


def test_append_failure_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "state"
    blocker.write_text("not a directory", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        ok = _append(
            blocker / "attach-reviews.jsonl", head="abc", verdict="APPROVE", comment_id="msg-9"
        )
    assert ok is False
    assert "repo=o/r pr=1 head=abc comment_id=msg-9" in caplog.text


def test_current_verdict_follows_posting_order_not_append_order(tmp_path: Path) -> None:
    # Review A posted first (msg-10) but its attestation was slow, so B (msg-11) appended first.
    path = tmp_path / "state" / "attach-reviews.jsonl"
    assert _append(path, head="abc", verdict="REQUEST_CHANGES", comment_id="msg-11")
    assert _append(path, head="abc", verdict="APPROVE", comment_id="msg-10")
    assert _append(path, head="def", verdict="APPROVE", comment_id="msg-9")
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    current = current_verdicts(rows)
    assert current[("o/r", 1, "abc")]["comment_id"] == "msg-11"
    assert current[("o/r", 1, "abc")]["verdict"] == "REQUEST_CHANGES"
    assert current[("o/r", 1, "def")]["comment_id"] == "msg-9"


def test_current_verdict_ranks_unnumbered_ids_below_numbered() -> None:
    base = {"repo": "o/r", "pr": 1, "head": "abc"}
    rows = [{**base, "comment_id": "msg-3"}, {**base, "comment_id": "x"}]
    assert current_verdicts(rows)[("o/r", 1, "abc")]["comment_id"] == "msg-3"
    only = [{**base, "comment_id": "x"}, {**base, "comment_id": "y"}]
    assert current_verdicts(only)[("o/r", 1, "abc")]["comment_id"] == "y"
