"""The D-3f calibration: the 34-item eval set, its scoring and the pass criteria (step 3).

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-12875 D-3f (group sizes, scoring
after the D-3d checks, pass criteria), msg-12903 (one inference per item, no delivery),
msg-15295 (n=14 positives), msg-12905 (record
``{tier, backend, passed_at, eval_set_sha256}``, written only by the calibration entry) and
msg-12909 D-3l steps 1-6 (lock, revoke, D-3j check, infer and score, re-check, publish).

Every reply is checked with :func:`check_serving_backend` before it is scored; a refused backend
trips the shared halt and ends the run without a record, so a record names the one backend all
34 replies were served by (Einstein msg-14526 advisory 2). Pinned by
``tests/test_etiquette_eval.py::test_backend_change_mid_run_writes_no_record`` and
``::test_unconfirmable_backend_writes_no_record``. A transport error ends the run without a
record (``::test_transport_error_writes_no_record``), and a previous record is withdrawn before
the first inference, so a failed re-run leaves none (``::test_failed_rerun_leaves_no_record``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .etiquette_backend import TIER_BACKENDS, check_serving_backend
from .etiquette_calibration import calibration_lock, publish_record, revoke_previous_record
from .etiquette_canonical import CanonicalText, build_messages
from .etiquette_factory import load_pass_record
from .etiquette_guard import EtiquetteHalt, check_before_send
from .etiquette_runner import reply_text
from .etiquette_stage import Infer
from .etiquette_verdict import EtiquetteVerdict, check_reply

logger = logging.getLogger(__name__)


class EvalGroup(StrEnum):
    CONFORMS = "conforms"
    MEANS_ONLY = "means_only"
    NO_RECOMMENDATION = "no_recommendation"
    BOTH = "both"


GROUP_SIZES: dict[EvalGroup, int] = {
    EvalGroup.CONFORMS: 14,
    EvalGroup.MEANS_ONLY: 8,
    EvalGroup.NO_RECOMMENDATION: 8,
    EvalGroup.BOTH: 4,
}
"""D-3f as revised in msg-15295: 14 positives (the certain count after selection), 8 means-only,
8 no-recommendation-only, 4 both (34 in all)."""

MIN_DETECTED: dict[EvalGroup, int] = {
    EvalGroup.MEANS_ONLY: 6,
    EvalGroup.NO_RECOMMENDATION: 6,
    EvalGroup.BOTH: 3,
}
MAX_FALSE_VIOLATES = 1


def min_conforms(n: int) -> int:
    """Positives judged ``conforms`` needed out of ``n``: ceil(0.8 * n) (Bohr msg-15295).

    Pinned by ``tests/test_etiquette_eval.py::test_min_conforms_rounds_up`` and
    ``::test_positive_threshold_scales_with_n``.
    """
    if n <= 0:
        raise ValueError("n must be positive")
    return math.ceil(4 * n / 5)


MIN_CONFORMS = min_conforms(GROUP_SIZES[EvalGroup.CONFORMS])


class EvalSetError(ValueError):
    pass


@dataclass(frozen=True)
class EvalItem:
    item_id: str
    group: EvalGroup
    ask: str


def load_eval_set(path: Path) -> tuple[list[EvalItem], str]:
    """Read the pre-registered JSONL eval set; any shape other than D-3f's 34 items is refused."""
    raw = path.read_bytes()
    items: list[EvalItem] = []
    for n, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            item = EvalItem(str(obj["id"]), EvalGroup(obj["group"]), obj["ask"])
        except (ValueError, KeyError, TypeError) as exc:
            raise EvalSetError(f"line {n}: {exc}") from exc
        if not isinstance(item.ask, str) or not item.ask.strip():
            raise EvalSetError(f"line {n}: ask must be a non-empty string")
        items.append(item)
    ids = [i.item_id for i in items]
    if len(set(ids)) != len(ids):
        raise EvalSetError("duplicate id")
    sizes = Counter(i.group for i in items)
    if dict(sizes) != GROUP_SIZES:
        raise EvalSetError(f"group sizes {dict(sizes)} != {GROUP_SIZES}")
    return items, hashlib.sha256(raw).hexdigest()


@dataclass
class EvalScore:
    """Counts per group of the verdict left after the D-3d checks."""

    counts: dict[EvalGroup, Counter[EtiquetteVerdict]] = field(
        default_factory=lambda: {g: Counter() for g in EvalGroup}
    )
    n_conforms: int = GROUP_SIZES[EvalGroup.CONFORMS]
    """The positive count fixed when the set was chosen, never the count scored (Einstein's
    review of msg-15295, advisory 1): a short run is judged against this ``n``, so missing
    positives count against it.
    Pinned by ``tests/test_etiquette_eval.py::test_short_positive_run_is_not_rescaled``."""

    def add(self, group: EvalGroup, verdict: EtiquetteVerdict) -> None:
        self.counts[group][verdict] += 1

    @property
    def passed(self) -> bool:
        pos = self.counts[EvalGroup.CONFORMS]
        if pos[EtiquetteVerdict.VIOLATES] > MAX_FALSE_VIOLATES:
            return False
        if pos[EtiquetteVerdict.CONFORMS] < min_conforms(self.n_conforms):
            return False
        return all(
            self.counts[g][EtiquetteVerdict.VIOLATES] >= need for g, need in MIN_DETECTED.items()
        )

    def as_dict(self) -> dict[str, dict[str, int]]:
        return {str(g): {str(v): c[v] for v in EtiquetteVerdict} for g, c in self.counts.items()}


class CalibrationOutcome(StrEnum):
    PASSED = "passed"
    FAILED_CRITERIA = "failed_criteria"
    REFUSED_BEFORE_SEND = "refused_before_send"
    BACKEND_REFUSED = "backend_refused"
    TRANSPORT_ERROR = "transport_error"
    PUBLISH_REFUSED = "publish_refused"


@dataclass
class CalibrationResult:
    outcome: CalibrationOutcome
    score: EvalScore
    inferences: int
    detail: str = ""

    @property
    def published(self) -> bool:
        return self.outcome is CalibrationOutcome.PASSED


async def run_calibration(
    *,
    data_dir: Path,
    halt: EtiquetteHalt,
    tier: str,
    canonical: CanonicalText,
    infer: Infer,
    items: Sequence[EvalItem],
    eval_set_sha256: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CalibrationResult:
    """D-3l steps 1-6. Raises ``CalibrationNotStartedError`` for steps 1-2 (no inference sent)."""
    score = EvalScore()
    sent = 0
    with calibration_lock(data_dir):
        revoke_previous_record(data_dir, now=now())
        for item in items:
            refusal = check_before_send(
                halt=halt,
                tier=tier,
                calibrating=True,
                pass_record=load_pass_record(data_dir),
                canonical_available=True,
                inference_in_flight=False,
            )
            if refusal is not None:
                return CalibrationResult(
                    CalibrationOutcome.REFUSED_BEFORE_SEND, score, sent, str(refusal)
                )
            sent += 1
            try:
                response = await infer(build_messages(canonical, item.ask))
            except Exception as exc:
                logger.error("etiquette calibration transport error: %s", exc)
                return CalibrationResult(
                    CalibrationOutcome.TRANSPORT_ERROR, score, sent, type(exc).__name__
                )
            backend = check_serving_backend(response, tier)
            if not backend.accepted:
                # D-3j: latch, then the shared flag, so production stops too; no record.
                halt.trip(f"calibration backend refused: {backend.refusal}")
                return CalibrationResult(
                    CalibrationOutcome.BACKEND_REFUSED, score, sent, str(backend.refusal)
                )
            try:
                text = reply_text(response)
            except (KeyError, IndexError, TypeError):
                score.add(item.group, EtiquetteVerdict.UNJUDGEABLE)
                continue
            reply = check_reply(text, canonical_text=canonical.text, ask=item.ask)
            score.add(item.group, reply.verdict)
        if not score.passed:
            return CalibrationResult(CalibrationOutcome.FAILED_CRITERIA, score, sent)
        record: dict[str, object] = {
            "tier": tier,
            "backend": TIER_BACKENDS[tier],
            "passed_at": now().isoformat(),
            "eval_set_sha256": eval_set_sha256,
        }
        if not publish_record(data_dir, halt, record):
            return CalibrationResult(CalibrationOutcome.PUBLISH_REFUSED, score, sent)
        return CalibrationResult(CalibrationOutcome.PASSED, score, sent)
