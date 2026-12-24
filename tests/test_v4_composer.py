"""Composer prompt v4 wiring: the flag, the refer-back envelope, the Tier-C substitution.

Thread T-decision-composer-prompt-v4-question-etiquette (design rev.2 §1-§2 msg-12836,
rev.5 §2 msg-12869 for the flag).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from spirrow_mindwire.decision_request.claude_code import (
    _SYSTEM_PROMPT_V3,
    _SYSTEM_PROMPT_V4,
    DEFAULT_PROMPT_VERSION,
    ClaudeCodeComposer,
    SubprocessResult,
)
from spirrow_mindwire.decision_request.cli import _apply_tier_c_substitution, compose_once
from spirrow_mindwire.decision_request.v4_answer import TIER_C_SUBSTITUTED_REASON
from spirrow_mindwire.decision_request.value_objects import (
    ComposerStatus,
    DecisionRequestEnvelope,
    DecisionRequestInput,
    ThreadTailMessage,
)


class _Runner:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.argv: list[str] = []

    def __call__(
        self,
        *,
        argv: list[str],
        input_bytes: bytes,
        cwd: str,
        timeout: float,
        env: dict[str, str],
    ) -> SubprocessResult:
        self.argv = argv
        payload = {"result": json.dumps(self.answer), "total_cost_usd": 0.01}
        return SubprocessResult(0, json.dumps(payload).encode("utf-8"), b"")


def _request() -> DecisionRequestInput:
    tail = (
        ThreadTailMessage(msg_id="msg-1", author="Bohr", body="Goal: no stutter for players."),
        ThreadTailMessage(msg_id="msg-2", author="Bohr", body="Frames or wall time?\nNEXT: human"),
    )
    return DecisionRequestInput(
        project="p",
        thread_id="T-x",
        last_msg_id="msg-2",
        stop_reason="human",
        rounds=1,
        thread_title="t",
        tail=tail,
        tail_requested=5,
        total_messages=2,
    )


HUMAN: dict[str, Any] = {
    "route": "human",
    "question": "Players see stutter. What should the optimisation improve?",
    "options": [
        {"id": "A", "label": "Remove the stutter", "gain": "smooth play", "loss": "2 days"},
        {"id": "B", "label": "Raise the average", "gain": "faster", "loss": "stutter stays"},
    ],
    "recommendation": "A",
    "recommendation_reason": "msg-1 names stutter as the goal",
    "unknowns": [],
}
REFER: dict[str, Any] = {
    "route": "refer_back",
    "kind": "means_only",
    "reason": "Frames vs wall time is a means; msg-1 states the goal.",
    "goal_msg_id": "msg-1",
}


def _envelope(answer: dict[str, Any], version: str) -> DecisionRequestEnvelope:
    composer = ClaudeCodeComposer(runner=_Runner(answer), cwd=".", prompt_version=version)
    return compose_once(composer, _request())


def test_v4_is_off_by_default() -> None:
    assert DEFAULT_PROMPT_VERSION == "3"
    runner = _Runner(HUMAN)
    composer = ClaudeCodeComposer(runner=runner, cwd=".")
    env = compose_once(composer, _request())
    assert _SYSTEM_PROMPT_V3 in runner.argv
    assert _SYSTEM_PROMPT_V4 not in runner.argv
    assert env.extras["prompt_version"] == "3"
    assert "composer_route" not in env.extras


def test_v4_flag_sends_the_v4_prompt() -> None:
    runner = _Runner(HUMAN)
    composer = ClaudeCodeComposer(runner=runner, cwd=".", prompt_version="4")
    env = compose_once(composer, _request())
    assert _SYSTEM_PROMPT_V4 in runner.argv
    assert env.composer_status is ComposerStatus.OK
    assert env.extras["prompt_version"] == "4"
    assert env.extras["composer_route"] == "human"


def test_unknown_prompt_version_is_refused() -> None:
    with pytest.raises(ValueError):
        ClaudeCodeComposer(runner=_Runner(HUMAN), cwd=".", prompt_version="5")


def test_v4_card_without_recommendation_is_an_error_not_a_card() -> None:
    answer = dict(HUMAN, recommendation=None, recommendation_reason=None)
    env = _envelope(answer, "4")
    assert env.composer_status is ComposerStatus.ERROR
    assert env.output is None


def test_v3_still_accepts_a_null_recommendation() -> None:
    answer = {k: v for k, v in HUMAN.items() if k != "route"}
    answer.update(recommendation=None, recommendation_reason=None)
    env = _envelope(answer, "3")
    assert env.composer_status is ComposerStatus.OK


def test_refer_back_answer_becomes_referred_envelope() -> None:
    env = _envelope(REFER, "4")
    assert env.composer_status is ComposerStatus.REFERRED
    assert env.output is None
    assert env.error
    assert env.extras["composer_route"] == "refer_back"
    assert env.extras["refer_back_kind"] == "means_only"
    assert env.extras["refer_back_goal"] == "msg-1"
    assert env.extras["refer_back_reason"].startswith("Frames vs wall time")
    assert env.extras["refer_back_tier_c_substituted"] == "false"
    # Round-trips through the on-disk shape.
    assert DecisionRequestEnvelope.from_json(env.to_json()) == env


def test_invalid_refer_back_is_an_error() -> None:
    env = _envelope(dict(REFER, goal_msg_id="msg-404"), "4")
    assert env.composer_status is ComposerStatus.ERROR


class TestTierCSubstitution:
    def _referred(self, kind: str = "means_only") -> DecisionRequestEnvelope:
        env = _envelope(dict(REFER, kind=kind), "4")
        assert env.composer_status is ComposerStatus.REFERRED
        return env

    def test_tier_c_head_turns_means_only_into_needs_supplement(self) -> None:
        head = "Which measure?\nASK: pick one\nTIER-C: cost\nNEXT: human"
        out = _apply_tier_c_substitution(self._referred(), head)
        assert out.extras["refer_back_kind"] == "needs_supplement"
        assert out.extras["refer_back_tier_c_substituted"] == "true"
        # PR #720 gate round 1, Obj-1-10: the diagnostic names the kind in force.
        assert out.error == "referred back to the agents (needs_supplement)"
        assert "means_only" not in (out.error or "")
        assert out.extras["refer_back_goal"] == "msg-1"
        # PR #721 gate round 1, Obj-1-1: the model's means_only reason is not carried over.
        assert out.extras["refer_back_reason"] == TIER_C_SUBSTITUTED_REASON

    def test_plain_head_keeps_means_only(self) -> None:
        env = self._referred()
        assert _apply_tier_c_substitution(env, "Which measure?\nNEXT: human") == env

    def test_unread_head_is_treated_as_tier_c(self) -> None:
        out = _apply_tier_c_substitution(self._referred(), None)
        assert out.extras["refer_back_kind"] == "needs_supplement"
        # PR #721 gate round 2, Obj-2-1: the reason must not claim the head IS Tier-C,
        # only that it has to be treated as such.
        reason = out.extras["refer_back_reason"]
        assert reason == TIER_C_SUBSTITUTED_REASON
        assert "must be treated as Tier-C" in reason
        assert "cannot be ruled out" in reason
        assert "is Tier-C" not in reason

    def test_needs_supplement_and_non_referred_are_untouched(self) -> None:
        env = self._referred("needs_supplement")
        assert _apply_tier_c_substitution(env, None) == env
        ok = _envelope(HUMAN, "4")
        assert _apply_tier_c_substitution(ok, None) == ok


def test_cli_capped_head_without_raw_body_is_treated_as_tier_c(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # PR #720 gate round 1, Obj-1-4: the fetcher returns no raw (pre-cap) head body, and
    # the capped body has lost the trailing TIER-C marker. The head cannot be cleared, so
    # means_only must still become needs_supplement.
    from io import StringIO

    from spirrow_mindwire.decision_request import claude_code as cc_mod
    from spirrow_mindwire.decision_request import cli as cli_mod
    from spirrow_mindwire.decision_request.cli import TailFetchResult, main

    full_head = "Frames or wall time?\n" + "x" * 300 + "\nASK: pick\nTIER-C: cost\nNEXT: human"

    async def fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        msgs = (
            ThreadTailMessage(msg_id="msg-1", author="Bohr", body="Goal: no stutter."),
            ThreadTailMessage(msg_id="msg-2", author="Bohr", body=full_head[:body_cap]),
        )
        return msgs, 2, sum(len(m.body) for m in msgs), True, None

    monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", fetch)
    monkeypatch.setattr(cc_mod, "_default_runner", _Runner(REFER))
    payload = {
        "schema_version": 1,
        "project": "p",
        "thread_id": "T-x",
        "last_msg_id": "msg-2",
        "stop_reason": "human",
        "rounds": 1,
        "thread_title": "t",
        "tail_requested": 0,
        "total_messages": 0,
        "tail": [],
    }
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
    rc = main(
        ["--backend", "claude-code", "--prompt-version", "4", "--tail", "2", "--body-cap", "100"]
    )
    assert rc == 0
    row = json.loads(capsys.readouterr().out)
    assert row["composer_status"] == "referred"
    assert row["extras"]["refer_back_kind"] == "needs_supplement"
    assert row["extras"]["refer_back_tier_c_substituted"] == "true"
    assert row["error"] == "referred back to the agents (needs_supplement)"


def test_cli_prompt_version_choices_follow_the_registry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # PR #721 gate round 1, Obj-1-7: one list of runnable versions, read by the CLI.
    from spirrow_mindwire.decision_request.claude_code import (
        _PROMPTS_BY_VERSION,
        RUNNABLE_PROMPT_VERSIONS,
    )
    from spirrow_mindwire.decision_request.cli import main

    assert set(RUNNABLE_PROMPT_VERSIONS) == set(_PROMPTS_BY_VERSION)
    with pytest.raises(SystemExit) as exc:
        main(["--prompt-version", "99"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_cli_prompt_version_parser_choices_equal_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PR #721 gate round 3 advisory: compare the parser's configured choices to the
    # registry exactly (an extra unsupported choice must fail), without reading
    # argparse's localised diagnostic text.
    import argparse

    from spirrow_mindwire.decision_request.claude_code import RUNNABLE_PROMPT_VERSIONS
    from spirrow_mindwire.decision_request.cli import main

    seen: list[object] = []
    real_add_argument = argparse.ArgumentParser.add_argument

    def spy(self: argparse.ArgumentParser, *args: Any, **kwargs: Any) -> argparse.Action:
        action = real_add_argument(self, *args, **kwargs)
        if "--prompt-version" in args:
            seen.append(action.choices)
        return action

    monkeypatch.setattr(argparse.ArgumentParser, "add_argument", spy)
    with pytest.raises(SystemExit):
        main(["--prompt-version", "99"])
    assert len(seen) == 1
    choices = seen[0]
    assert choices is not None
    assert list(choices) == list(RUNNABLE_PROMPT_VERSIONS)  # type: ignore[call-overload]
