"""``DecisionResult`` — what one Decider call hands back to the Conductor hook.

Spec: Bohr msg-4182 (composite result, after Einstein msg-4181), msg-4184 (``actionable_verdict``
+ invariants, after msg-4183), msg-4186 (scope lives only on ``TierCVerdict.scope``; outcome is
4-valued, after msg-4185), msg-4188 (``/v1/decide`` is always called, so ``decision_id`` is
present on every outcome but ``TRANSPORT_ERROR``).

Why a composite and not ``TierCVerdict | None``: when the provider was Null, or the answers were
malformed, there is no verdict — but Lexora still wrote a decision row, and the ``decision_id`` is
the §6 join key (thread_id + round + decision_id). Returning bare ``None`` would drop it in
transit (msg-4181). So ``None`` from ``Decider.evaluate`` means only "the Decider was not called"
(backend off / tierc mode off / ``parsed_next != "human"``); every call that reached for Lexora
returns a :class:`DecisionResult`, success or failure.

**Who may read what (msg-4184).** Anything that *acts* — stop decisions, annotate, a future
bounce, ``skip_naysayer_when_confirmed`` — reads :attr:`DecisionResult.actionable_verdict` and
nothing else. The raw :attr:`DecisionResult.verdict` field is for ``log_decision`` and the replay
record only (the §6.3 scope-split tally needs the out-of-gate records). A grep-level test pins
that the hook does not read ``.verdict`` directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from spirrow_mindwire.decider.questions import TIERC_QUESTIONS_VERSION
from spirrow_mindwire.decider.verdict import AnyTierCVerdict, TierCScope, TierCV2Verdict


class DecisionOutcome(StrEnum):
    """How far one ``/v1/decide`` call got (msg-4186: 4 values, no scope in here)."""

    EVALUATED = "evaluated"
    """A non-null provider answered the verdict questions in range; a verdict was synthesised.
    v1: all 6 (``evaluate_tierc`` in the grey zone, ``build_out_of_gate_verdict`` outside it);
    v2: ``should_ask_human`` (``evaluate_tierc_v2``, every turn — no grey-zone gating)."""

    NO_VERDICT_NULL = "no_verdict_null"
    """``provider == "null"`` — NullProvider's flat 0.5s would sum to 1.5 genuine and read as
    CONFIRMED every time, so no verdict is built (msg-4180 §2-2)."""

    NO_VERDICT_MALFORMED = "no_verdict_malformed"
    """A verdict answer was missing, the wrong type, or outside [0, 1] — no partial synthesis
    (§2-3). In v2 only ``should_ask_human`` counts; a bad ``matched_rule`` does not make the
    record MALFORMED (it is display-only — msg-4380 Δ3)."""

    TRANSPORT_ERROR = "transport_error"
    """Connection failure, timeout, non-200, or an envelope with no usable ``decision_id`` /
    ``provider`` (§2-4). The only outcome allowed to carry ``decision_id=None``."""


@dataclass(frozen=True)
class DecisionResult:
    """One Decider call's result, carried intact to ``log_decision`` (msg-4182).

    The v2 fields (msg-4380 Δ3 / msg-4382 Objection 2) are ``None`` on a v1 result:

    * ``matched_rule`` — the rule id (or ``none``) Lexora chose for ``matched_rule``; ``None``
      when the answer was missing / invalid (then ``matched_rule_error`` says why) or no answer
      was obtained at all. Display / log only — never part of the verdict.
    * ``matched_rule_source`` — how ``matched_rule`` was obtained: ``"choice"`` (a ``choice``
      question; the only path built — Lexora accepts ``choice``, so msg-4382's noul-argmax
      fallback is not needed). ``None`` whenever ``matched_rule`` is ``None`` (msg-4629 §2), so
      ``"choice"`` always comes with a value.
    * ``rules_sha256`` — sha256 of the rules file the questions were built from.
    * ``rules_commit`` / ``rules_via`` / ``rules_fetched_at`` / ``rules_note`` — the spirrow-docs
      version the rules came from (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809
      Obj-1-4): commit sha, route (``magickit`` / ``clone`` / ``clone-stale``), fetch time, and
      the "fetch 失敗、コミット <sha> で判定" note on a stale read. ``None`` when the adapter was
      built from a local file (the legacy path removed in PR-B2b).
    """

    outcome: DecisionOutcome
    decision_id: str | None
    provider: str | None
    raw_answers: Mapping[str, Any] | None
    verdict: AnyTierCVerdict | None
    policy: str
    questions_version: str = TIERC_QUESTIONS_VERSION
    latency_ms: int | None = None
    error: str | None = None
    matched_rule: str | None = None
    matched_rule_source: str | None = None
    matched_rule_error: str | None = None
    rules_sha256: str | None = None
    rules_commit: str | None = None
    rules_via: str | None = None
    rules_fetched_at: str | None = None
    rules_note: str | None = None

    def __post_init__(self) -> None:
        # msg-4186 invariants (msg-4184 §4 as amended): verdict present iff EVALUATED; a missing
        # decision_id only on TRANSPORT_ERROR (msg-4188: Lexora is always called, so every other
        # outcome has one).
        if self.outcome is DecisionOutcome.EVALUATED:
            if self.verdict is None:
                raise ValueError("DecisionResult: outcome=EVALUATED requires a verdict")
        elif self.verdict is not None:
            raise ValueError(
                f"DecisionResult: outcome={self.outcome.value} must not carry a verdict"
            )
        if self.decision_id is None and self.outcome is not DecisionOutcome.TRANSPORT_ERROR:
            raise ValueError(
                f"DecisionResult: decision_id=None is only allowed on TRANSPORT_ERROR "
                f"(got outcome={self.outcome.value})"
            )

    @property
    def actionable_verdict(self) -> AnyTierCVerdict | None:
        """The only verdict anything may act on (msg-4184 §1, as amended by msg-4186).

        ``EVALUATED`` **and** ``scope is IN_GATE``. An out-of-gate record (grey-zone outside,
        or ``gate_result is None``) is EVALUATED too, and returns ``None`` here — it exists to
        be counted, never to change a stop.
        """
        if (
            self.outcome is DecisionOutcome.EVALUATED
            and self.verdict is not None
            and self.verdict.scope is TierCScope.IN_GATE
        ):
            return self.verdict
        return None


def decision_result_to_dict(dr: DecisionResult) -> dict[str, Any]:
    """Flat JSON-ready view shared by ``log_decision`` and the replay record (msg-4182)."""
    v = dr.verdict
    out: dict[str, Any] = {
        "outcome": dr.outcome.value,
        "decision_id": dr.decision_id,
        "provider": dr.provider,
        "raw_answers": dict(dr.raw_answers) if dr.raw_answers is not None else None,
        "verdict": _verdict_to_dict(v),
        "policy": dr.policy,
        "questions_version": dr.questions_version,
        "latency_ms": dr.latency_ms,
        "error": dr.error,
        "matched_rule": dr.matched_rule,
        "matched_rule_source": dr.matched_rule_source,
        "matched_rule_error": dr.matched_rule_error,
        "rules_sha256": dr.rules_sha256,
    }
    # The spirrow-docs version fields ride on the same line only when known (Obj-1-4), so a
    # row from the legacy local-file path keeps its old key set.
    if dr.rules_commit is not None:
        out["rules_commit"] = dr.rules_commit
        out["rules_via"] = dr.rules_via
        out["rules_fetched_at"] = dr.rules_fetched_at
        if dr.rules_note is not None:
            out["rules_note"] = dr.rules_note
    return out


def _verdict_to_dict(v: AnyTierCVerdict | None) -> dict[str, Any] | None:
    """v1: genuine / spurious scores; v2: ``ask_score``. Both carry kind / scope / fired_reason."""
    if v is None:
        return None
    if isinstance(v, TierCV2Verdict):
        return {
            "kind": v.kind.value,
            "scope": v.scope.value,
            "ask_score": v.ask_score,
            "fired_reason": v.fired_reason,
        }
    return {
        "kind": v.kind.value,
        "scope": v.scope.value,
        "genuine_score": v.genuine_score,
        "spurious_score": v.spurious_score,
        "fired_reason": v.fired_reason,
    }


__all__ = [
    "DecisionOutcome",
    "DecisionResult",
    "decision_result_to_dict",
]
