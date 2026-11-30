"""Capacity check (E-2) and enabling condition (EN) for the widened gate input.

Thread T-gate-diff-context-truncates-branch-bodies. The widened input (whole syntactic units
around each change, instead of 3 lines of context) has its own capacity limit, separate from the
150k-character reviewability cap that stays on the raw U=3 diff (Takahito msg-9783 items 1-2).

E-2 (Bohr msg-9788, kept by v3.8 msg-9790): each finished prompt, pass 1 and pass 2 separately, must
satisfy::

    characters <= 400,000  AND  UTF-8 bytes <= k * CODEX_TIER_PROMPT_TOKEN_BUDGET

Over either limit the input generation fails explicitly before any call. It never falls back to
3-line context and never truncates.

EN (v3.8, Einstein's formula, msg-9789)::

    can_enable = (backstop_confirmed AND calibration_available) OR byte_bound_confirmed
    k = k_calibrated  if backstop_confirmed AND calibration_available
        1             otherwise, if byte_bound_confirmed

Each flag carries its evidence (a commit, document path or ledger range). Enabling the switch is
refused unless EN holds. This is a technical condition only: switch-on also needs a production
permission that this code does not model.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.naysayer.principles import CODEX_TIER_PROMPT_TOKEN_BUDGET

# msg-9783 item 2 (Takahito's guide, ~400k characters); kept as the character limit by v3.5-v3.8.
WIDENED_PROMPT_MAX_CHARS = 400_000


class CapacitySource(StrEnum):
    """Where ``k`` came from; logged with every review (v3.8 §2)."""

    CALIBRATED = "calibrated"
    BYTE_BOUND = "byte-bound"


class WidenedInputConfigError(ValueError):
    """The widened-input settings are inconsistent, or ask to enable without EN holding."""


@dataclass(frozen=True)
class Confirmation:
    """One EN flag. ``confirmed`` is only accepted together with non-empty ``evidence``."""

    confirmed: bool = False
    evidence: str = ""

    def __post_init__(self) -> None:
        if self.confirmed and not self.evidence.strip():
            raise WidenedInputConfigError("a confirmed flag needs its evidence")


def can_enable(*, backstop: bool, calibration: bool, byte_bound: bool) -> bool:
    """EN, exactly as written in v3.8 (pinned for all 8 cases by
    ``tests/test_gate_input_capacity.py::test_en_truth_table``)."""
    return (backstop and calibration) or byte_bound


@dataclass(frozen=True)
class WidenedInputSettings:
    """The switch, its three EN flags and the calibrated coefficient.

    The defaults are the state PR-0 measured (``docs/measurements/gate-widened-input-pr0.md`` §5):
    every flag false, so the switch is off and cannot be turned on.
    """

    enabled: bool = False
    backstop: Confirmation = field(default_factory=Confirmation)
    calibration: Confirmation = field(default_factory=Confirmation)
    byte_bound: Confirmation = field(default_factory=Confirmation)
    k_calibrated: float | None = None

    def __post_init__(self) -> None:
        if self.calibration.confirmed and (
            self.k_calibrated is None
            or not math.isfinite(self.k_calibrated)
            or self.k_calibrated <= 0
        ):
            raise WidenedInputConfigError("calibration is confirmed but k_calibrated is unset")
        if self.enabled and not self.en:
            raise WidenedInputConfigError(
                "the widened input cannot be enabled: EN = (backstop AND calibration) OR "
                "byte_bound does not hold"
            )

    @property
    def en(self) -> bool:
        return can_enable(
            backstop=self.backstop.confirmed,
            calibration=self.calibration.confirmed,
            byte_bound=self.byte_bound.confirmed,
        )

    def select_k(self) -> tuple[float, CapacitySource] | None:
        """``(k, source)`` per v3.8, or ``None`` when EN does not hold."""
        if self.backstop.confirmed and self.calibration.confirmed:
            assert self.k_calibrated is not None  # __post_init__
            return self.k_calibrated, CapacitySource.CALIBRATED
        if self.byte_bound.confirmed:
            return 1.0, CapacitySource.BYTE_BOUND
        return None


def flatten_for_lexora(messages: Sequence[ChatMessage]) -> str:
    """The single prompt Lexora's ``request_to_prompt`` builds from ``messages``.

    Each message becomes ``[role]\\n<text>`` and they are joined by blank lines (read in
    spirrow-lexora ``codex.py`` at ``3e19e90``, recorded in the PR-0 measurement doc §2(a)). The
    capacity check measures this string, because it is what reaches codex.
    """
    return "\n\n".join(f"[{m.role}]\n{m.content or ''}" for m in messages)


@dataclass(frozen=True)
class CapacityVerdict:
    pass_name: str
    chars: int
    utf8_bytes: int
    max_chars: int
    max_bytes: int
    k: float
    source: CapacitySource

    @property
    def ok(self) -> bool:
        return self.chars <= self.max_chars and self.utf8_bytes <= self.max_bytes

    def describe(self) -> str:
        return (
            f"{self.pass_name}: {self.chars} chars (max {self.max_chars}), "
            f"{self.utf8_bytes} UTF-8 bytes (max {self.max_bytes} = k {self.k:g} x "
            f"{CODEX_TIER_PROMPT_TOKEN_BUDGET}, {self.source.value})"
        )


class WidenedInputCapacityError(Exception):
    """A finished prompt is over E-2. The review must not be sent, cut, or retried at U=3."""

    def __init__(self, verdict: CapacityVerdict) -> None:
        super().__init__(f"widened gate input over capacity: {verdict.describe()}")
        self.verdict = verdict


def measure_prompt(
    pass_name: str,
    messages: Sequence[ChatMessage],
    *,
    k: float,
    source: CapacitySource,
    budget: int = CODEX_TIER_PROMPT_TOKEN_BUDGET,
) -> CapacityVerdict:
    """E-2 for one finished prompt. Bytes decide where characters and bytes disagree
    (``tests/test_gate_input_capacity.py::test_bytes_not_chars_decide_for_japanese_and_emoji``)."""
    text = flatten_for_lexora(messages)
    return CapacityVerdict(
        pass_name=pass_name,
        chars=len(text),
        utf8_bytes=len(text.encode("utf-8")),
        max_chars=WIDENED_PROMPT_MAX_CHARS,
        max_bytes=math.floor(k * budget),
        k=k,
        source=source,
    )


def require_within_capacity(
    pass_name: str,
    messages: Sequence[ChatMessage],
    *,
    k: float,
    source: CapacitySource,
    budget: int = CODEX_TIER_PROMPT_TOKEN_BUDGET,
) -> CapacityVerdict:
    """Return the verdict, or raise :class:`WidenedInputCapacityError` when over either limit."""
    verdict = measure_prompt(pass_name, messages, k=k, source=source, budget=budget)
    if not verdict.ok:
        raise WidenedInputCapacityError(verdict)
    return verdict
