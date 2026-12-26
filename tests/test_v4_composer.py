"""Composer prompt v4 wiring: the flag, the refer-back envelope, the Tier-C substitution.

Thread T-decision-composer-prompt-v4-question-etiquette (design rev.2 §1-§2 msg-12836,
rev.5 §2 msg-12869 for the flag).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from spirrow_mindwire.decision_request.claude_code import (
    _SYSTEM_PROMPT_V3,
    _SYSTEM_PROMPT_V4,
    _SYSTEM_PROMPT_V5,
    DEFAULT_PROMPT_VERSION,
    PROMPT_DIGESTS,
    PROMPT_VERSION,
    RUNNABLE_PROMPT_VERSIONS,
    ClaudeCodeComposer,
    SubprocessResult,
)
from spirrow_mindwire.decision_request.cli import (
    _head_is_tier_c,
    _refuse_refer_back_on_tier_c,
    compose_once,
)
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
        self.input_bytes = b""
        self.calls = 0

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
        self.input_bytes = input_bytes
        self.calls += 1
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


def _envelope(
    answer: dict[str, Any], version: str, *, tier_c: bool = False
) -> DecisionRequestEnvelope:
    composer = ClaudeCodeComposer(runner=_Runner(answer), cwd=".", prompt_version=version)
    composer.head_tier_c = tier_c
    return compose_once(composer, _request())


def test_v4_is_off_by_default() -> None:
    assert DEFAULT_PROMPT_VERSION == "3"
    runner = _Runner(HUMAN)
    composer = ClaudeCodeComposer(runner=runner, cwd=".")
    env = compose_once(composer, _request())
    assert _SYSTEM_PROMPT_V3 in runner.argv
    assert _SYSTEM_PROMPT_V5 not in runner.argv
    assert env.extras["prompt_version"] == "3"
    assert "composer_route" not in env.extras


def test_v5_flag_sends_the_v5_prompt() -> None:
    runner = _Runner(HUMAN)
    composer = ClaudeCodeComposer(runner=runner, cwd=".", prompt_version="5")
    env = compose_once(composer, _request())
    assert _SYSTEM_PROMPT_V5 in runner.argv
    assert _SYSTEM_PROMPT_V4 not in runner.argv
    assert env.composer_status is ComposerStatus.OK
    assert env.extras["prompt_version"] == "5"
    assert env.extras["composer_route"] == "human"


@pytest.mark.parametrize("version", ["4", "999", "", "6"])
def test_retired_or_unknown_prompt_version_is_refused_before_any_call(version: str) -> None:
    # msg-13955 / msg-13956 Obj-5-1: "4" is retired and refused like an unregistered value,
    # and neither reaches the model.
    runner = _Runner(HUMAN)
    with pytest.raises(ValueError):
        ClaudeCodeComposer(runner=runner, cwd=".", prompt_version=version)
    assert runner.calls == 0


def test_runnable_versions_are_3_and_5_and_the_v4_digest_row_is_kept() -> None:
    # D-54: the "4" row stays as history, unedited; it is no longer runnable.
    assert RUNNABLE_PROMPT_VERSIONS == ("3", "5")
    assert PROMPT_VERSION == "5"
    assert PROMPT_DIGESTS["4"] == (
        "21b8e9f218f3e16fb7b4f9d3484c9671235fb8d842005cbdf2fc101a1156f6bb"
    )
    assert hashlib.sha256(_SYSTEM_PROMPT_V4.encode("utf-8")).hexdigest() == PROMPT_DIGESTS["4"]
    assert hashlib.sha256(_SYSTEM_PROMPT_V5.encode("utf-8")).hexdigest() == PROMPT_DIGESTS["5"]


def test_v5_prompt_tells_the_model_about_tier_c_and_recommendation_absent() -> None:
    for phrase in ("tier_c: true", "tier_c_unwritable", "recommendation_absent"):
        assert phrase in _SYSTEM_PROMPT_V5
        assert phrase not in _SYSTEM_PROMPT_V4
    # PR #762 gate round 1, Obj-1-5 (fix_cut): v5 offers no not_needed card.
    assert "not_needed" not in _SYSTEM_PROMPT_V5


def test_v4_card_without_recommendation_is_an_error_not_a_card() -> None:
    answer = dict(HUMAN, recommendation=None, recommendation_reason=None)
    env = _envelope(answer, "5")
    assert env.composer_status is ComposerStatus.ERROR
    assert env.output is None


def test_v3_still_accepts_a_null_recommendation() -> None:
    answer = {k: v for k, v in HUMAN.items() if k != "route"}
    answer.update(recommendation=None, recommendation_reason=None)
    env = _envelope(answer, "3")
    assert env.composer_status is ComposerStatus.OK


def test_refer_back_answer_becomes_referred_envelope() -> None:
    env = _envelope(REFER, "5")
    assert env.composer_status is ComposerStatus.REFERRED
    assert env.output is None
    assert env.error
    assert env.extras["composer_route"] == "refer_back"
    assert env.extras["refer_back_kind"] == "means_only"
    assert env.extras["refer_back_goal"] == "msg-1"
    assert env.extras["refer_back_reason"].startswith("Frames vs wall time")
    # Round-trips through the on-disk shape.
    assert DecisionRequestEnvelope.from_json(env.to_json()) == env


def test_invalid_refer_back_is_an_error() -> None:
    env = _envelope(dict(REFER, goal_msg_id="msg-404"), "5")
    assert env.composer_status is ComposerStatus.ERROR


NO_REC_TIER_C: dict[str, Any] = dict(
    HUMAN,
    recommendation=None,
    recommendation_reason=None,
    recommendation_absent={"kind": "tier_c_unwritable", "reason": "no tail fact favours one"},
)

TIER_C_HEAD = "Which measure?\nASK: pick one\nTIER-C: cost\nNEXT: human"


class TestHeadTierC:
    """msg-13958 option (i): the head's Tier-C status is read before the call and a
    Tier-C question is never sent back (question etiquette v1.2 §0/§6)."""

    def test_head_reading_uses_the_conductor_reader_and_unread_is_tier_c(self) -> None:
        assert _head_is_tier_c(TIER_C_HEAD) is True
        assert _head_is_tier_c("Which measure?\nNEXT: human") is False
        assert _head_is_tier_c(None) is True

    @pytest.mark.parametrize("kind", ["means_only", "needs_supplement"])
    def test_tier_c_head_turns_both_refer_back_kinds_into_error(self, kind: str) -> None:
        answer = dict(REFER, kind=kind)
        assert _envelope(answer, "5").composer_status is ComposerStatus.REFERRED
        env = _envelope(answer, "5", tier_c=True)
        # Was REFERRED (means_only -> needs_supplement) before msg-13958; now ERROR.
        assert env.composer_status is ComposerStatus.ERROR
        assert env.output is None
        assert "refer_back_kind" not in env.extras

    @pytest.mark.parametrize("kind", ["means_only", "needs_supplement"])
    def test_referred_envelope_on_a_tier_c_head_becomes_error(self, kind: str) -> None:
        env = _envelope(dict(REFER, kind=kind), "5")
        out = _refuse_refer_back_on_tier_c(env, tier_c=True)
        assert out.composer_status is ComposerStatus.ERROR
        assert out.output is None
        assert out.error and "Tier-C" in out.error and kind in out.error
        assert not any(k.startswith("refer_back_") for k in out.extras)
        assert "composer_route" not in out.extras
        # A plain head keeps the refer-back exactly.
        assert _refuse_refer_back_on_tier_c(env, tier_c=False) == env

    def test_non_referred_envelopes_are_untouched(self) -> None:
        ok = _envelope(HUMAN, "5")
        assert _refuse_refer_back_on_tier_c(ok, tier_c=True) == ok
        bad = _envelope(dict(REFER, goal_msg_id="msg-404"), "5")
        assert _refuse_refer_back_on_tier_c(bad, tier_c=True) == bad

    def test_tier_c_card_without_recommendation_reaches_the_person_flagged(self) -> None:
        env = _envelope(NO_REC_TIER_C, "5", tier_c=True)
        assert env.composer_status is ComposerStatus.OK
        assert env.output is not None and env.output.recommendation is None
        assert env.extras["recommendation_absent_kind"] == "tier_c_unwritable"
        assert env.extras["recommendation_shortfall"] == "true"
        assert env.extras["recommendation_absent_reason"] == "no tail fact favours one"
        assert DecisionRequestEnvelope.from_json(env.to_json()) == env

    def test_not_needed_card_on_a_plain_head_is_an_error(self) -> None:
        # PR #762 gate round 1, Obj-1-5 (fix_cut): before, this was an OK card with
        # recommendation_absent_kind=not_needed and no shortfall.
        answer = dict(
            NO_REC_TIER_C,
            recommendation_absent={"kind": "not_needed", "reason": "asks only for a token"},
        )
        env = _envelope(answer, "5")
        assert env.composer_status is ComposerStatus.ERROR
        assert "recommendation_absent_kind" not in env.extras

    def test_plain_head_without_recommendation_is_still_an_error(self) -> None:
        env = _envelope(NO_REC_TIER_C, "5")
        assert env.composer_status is ComposerStatus.ERROR

    @pytest.mark.parametrize("tier_c", [True, False])
    def test_tier_c_reaches_the_v4_user_prompt(self, tier_c: bool) -> None:
        runner = _Runner(HUMAN)
        composer = ClaudeCodeComposer(runner=runner, cwd=".", prompt_version="5")
        composer.head_tier_c = tier_c
        compose_once(composer, _request())
        assert f"tier_c: {'true' if tier_c else 'false'}".encode() in runner.input_bytes

    def test_unclassified_v5_head_is_tier_c(self) -> None:
        # PR #762 gate round 1, Obj-1-4: a composer nobody classified sends tier_c: true
        # and refuses a refer-back, the same as an unreadable head.
        runner = _Runner(REFER)
        composer = ClaudeCodeComposer(runner=runner, cwd=".", prompt_version="5")
        assert composer.head_tier_c is None
        env = compose_once(composer, _request())
        assert b"tier_c: true" in runner.input_bytes
        assert env.composer_status is ComposerStatus.ERROR

    def test_reused_composer_does_not_carry_clearance(self) -> None:
        # PR #762 gate round 2, Obj-2-5: head A is cleared and composed; head B on the
        # same composer is not classified, so it is Tier-C and its refer-back is refused.
        runner = _Runner(REFER)
        composer = ClaudeCodeComposer(runner=runner, cwd=".", prompt_version="5")
        composer.head_tier_c = False
        first = compose_once(composer, _request())
        assert b"tier_c: false" in runner.input_bytes
        assert first.composer_status is ComposerStatus.REFERRED
        assert composer.head_tier_c is None
        second = compose_once(composer, _request())
        assert b"tier_c: true" in runner.input_bytes
        assert second.composer_status is ComposerStatus.ERROR

    def test_classification_is_cleared_when_composition_fails(self) -> None:
        composer = ClaudeCodeComposer(
            runner=_Runner({"route": "nope"}), cwd=".", prompt_version="5"
        )
        composer.head_tier_c = False
        env = compose_once(composer, _request())
        assert env.composer_status is ComposerStatus.ERROR
        assert composer.head_tier_c is None

    def test_v3_user_prompt_and_result_ignore_head_tier_c(self) -> None:
        plain, marked = _Runner(HUMAN), _Runner(HUMAN)
        a = ClaudeCodeComposer(runner=plain, cwd=".")
        b = ClaudeCodeComposer(runner=marked, cwd=".")
        b.head_tier_c = True
        env_a, env_b = compose_once(a, _request()), compose_once(b, _request())
        assert plain.input_bytes == marked.input_bytes
        assert b"tier_c:" not in plain.input_bytes
        assert env_a.output == env_b.output and env_a.composer_status == env_b.composer_status


def test_cli_capped_head_without_raw_body_is_treated_as_tier_c(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # PR #720 gate round 1, Obj-1-4: the fetcher returns no raw (pre-cap) head body, and
    # the capped body has lost the trailing TIER-C marker. The head cannot be cleared, so it
    # is Tier-C: the composer is told so, and a refer-back answer becomes ERROR (msg-13958;
    # before that it became a needs_supplement refer-back).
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
        ["--backend", "claude-code", "--prompt-version", "5", "--tail", "2", "--body-cap", "100"]
    )
    assert rc == 0
    row = json.loads(capsys.readouterr().out)
    assert row["composer_status"] == "error"
    assert "refer_back_kind" not in row["extras"]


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
