"""E-2 capacity check and EN enabling condition (T-gate-diff-context-truncates-branch-bodies)."""

from __future__ import annotations

import itertools

import pytest

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.naysayer.gate_input.capacity import (
    WIDENED_PROMPT_MAX_CHARS,
    CapacitySource,
    Confirmation,
    WidenedInputCapacityError,
    WidenedInputConfigError,
    WidenedInputSettings,
    can_enable,
    flatten_for_lexora,
    measure_prompt,
    require_within_capacity,
)
from spirrow_mindwire.naysayer.principles import (
    CODEX_CONTEXT_WINDOW_TOKENS,
    CODEX_HARNESS_RESERVE_TOKENS,
    CODEX_OUTPUT_RESERVE_TOKENS,
    CODEX_TIER_PROMPT_CHAR_LIMIT,
    CODEX_TIER_PROMPT_TOKEN_BUDGET,
)


def _flag(on: bool) -> Confirmation:
    return Confirmation(True, "evidence: test") if on else Confirmation()


def test_token_budget_is_the_same_three_terms() -> None:
    assert CODEX_TIER_PROMPT_TOKEN_BUDGET == 145_536
    assert CODEX_TIER_PROMPT_TOKEN_BUDGET == (
        CODEX_CONTEXT_WINDOW_TOKENS - CODEX_HARNESS_RESERVE_TOKENS - CODEX_OUTPUT_RESERVE_TOKENS
    )
    # The old name keeps its value and meaning.
    assert CODEX_TIER_PROMPT_CHAR_LIMIT == CODEX_TIER_PROMPT_TOKEN_BUDGET


# AC-10: every combination of the three flags.
@pytest.mark.parametrize(
    ("backstop", "calibration", "byte_bound"), list(itertools.product([False, True], repeat=3))
)
def test_en_truth_table(backstop: bool, calibration: bool, byte_bound: bool) -> None:
    expected_en = (backstop and calibration) or byte_bound
    assert can_enable(backstop=backstop, calibration=calibration, byte_bound=byte_bound) is (
        expected_en
    )

    def settings(enabled: bool) -> WidenedInputSettings:
        return WidenedInputSettings(
            enabled=enabled,
            backstop=_flag(backstop),
            calibration=_flag(calibration),
            byte_bound=_flag(byte_bound),
            k_calibrated=2.5 if calibration else None,
        )

    off = settings(False)
    assert off.en is expected_en
    if expected_en:
        on = settings(True)
        k = on.select_k()
        if backstop and calibration:
            # Einstein's case: backstop + calibration, byte-bound unconfirmed -> k_calibrated.
            assert k == (2.5, CapacitySource.CALIBRATED)
        else:
            assert k == (1.0, CapacitySource.BYTE_BOUND)
    else:
        assert off.select_k() is None
        with pytest.raises(WidenedInputConfigError):
            settings(True)


def test_default_settings_are_off_and_cannot_enable() -> None:
    s = WidenedInputSettings()
    assert s.enabled is False
    assert s.en is False
    assert s.select_k() is None


def test_confirmed_flag_needs_evidence() -> None:
    with pytest.raises(WidenedInputConfigError):
        Confirmation(True, "  ")


def test_calibration_without_k_is_rejected() -> None:
    with pytest.raises(WidenedInputConfigError):
        WidenedInputSettings(calibration=_flag(True), k_calibrated=None)


def test_flatten_matches_lexora_request_to_prompt() -> None:
    msgs = [ChatMessage(role="system", content="S"), ChatMessage(role="user", content="U")]
    assert flatten_for_lexora(msgs) == "[system]\nS\n\n[user]\nU"


def _prompt(body: str) -> list[ChatMessage]:
    return [ChatMessage(role="user", content=body)]


def test_ascii_200k_passes_at_k3_and_fails_at_k1() -> None:
    # AC-7's injected-k part on the check itself (the driver-level AC-7 is separate).
    msgs = _prompt("a" * 200_000)
    ok = require_within_capacity("pass-1", msgs, k=3, source=CapacitySource.CALIBRATED)
    assert ok.ok
    with pytest.raises(WidenedInputCapacityError) as exc:
        require_within_capacity("pass-1", msgs, k=1, source=CapacitySource.BYTE_BOUND)
    assert exc.value.verdict.utf8_bytes > CODEX_TIER_PROMPT_TOKEN_BUDGET


def test_chars_limit_applies_even_when_bytes_fit() -> None:
    msgs = _prompt("a" * WIDENED_PROMPT_MAX_CHARS)  # + "[user]\n" makes it one over
    v = measure_prompt("pass-2", msgs, k=10, source=CapacitySource.CALIBRATED)
    assert v.utf8_bytes <= v.max_bytes
    assert v.chars > WIDENED_PROMPT_MAX_CHARS
    assert not v.ok


# AC-9: Japanese + emoji, where a character count would pass and the byte count fails.
def test_bytes_not_chars_decide_for_japanese_and_emoji() -> None:
    budget = 1_000
    body = ("日本語" * 100) + ("🙂" * 50)  # 350 chars; 900 + 200 = 1,100 bytes
    msgs = _prompt(body)
    v = measure_prompt("pass-1", msgs, k=1, source=CapacitySource.BYTE_BOUND, budget=budget)
    assert v.chars <= budget  # a character count would let it through
    assert v.utf8_bytes > budget
    assert not v.ok
    with pytest.raises(WidenedInputCapacityError):
        require_within_capacity(
            "pass-1", msgs, k=1, source=CapacitySource.BYTE_BOUND, budget=budget
        )
