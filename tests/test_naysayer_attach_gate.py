"""PR-gate attachment stage (T-naysayer-reads-the-repo-read-only, PR 1)."""

from __future__ import annotations

import json

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.attach_gate import attach_stage
from spirrow_mindwire.naysayer.gate_input.capacity import flatten_for_lexora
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
