"""Run D-3b rows 1-6 for one turn — precheck → EtiquetteRunner → after_stage.

Spec: thread T-question-etiquette-obligations-and-jev — D-3b table (msg-12901), D-3e (msg-12875),
D-3j / D-3k (msg-12907). The hook stays an observer: this returns a result for the Conductor to
act on; it never changes delivery itself. Any exception keeps the existing delivery
(fail-closed toward the human, msg-12789 制約).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .etiquette_canonical import (
    CanonicalText,
    bounce_record,
    bounce_text,
    build_messages,
    log_fields,
)
from .etiquette_guard import PassRecord, check_before_send
from .etiquette_runner import EtiquetteRunner
from .etiquette_table import EtiquetteAction, EtiquetteDisposition, after_stage, precheck

logger = logging.getLogger(__name__)

Infer = Callable[[list[dict[str, str]]], Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class EtiquetteDeps:
    """What the Conductor supplies per turn. ``canonical`` is this tick's single fetch (D-3e)."""

    tierc_mode: str
    tier: str
    runner: EtiquetteRunner
    infer: Infer
    canonical: CanonicalText | None
    pass_record: PassRecord | None


@dataclass(frozen=True)
class EtiquetteResult:
    disposition: EtiquetteDisposition
    record: dict[str, Any] = field(default_factory=dict)
    bounce_text: str | None = None


async def run_etiquette(
    deps: EtiquetteDeps,
    *,
    etiquette_mode: str,
    first_stage_confirmed_to_human: bool,
    head: str,
    ask: str | None,
    delivered: asyncio.Event | None = None,
) -> EtiquetteResult | None:
    """One turn through rows 1-6. ``None`` means the stage failed: keep the existing delivery.

    Pinned by ``tests/test_etiquette_stage.py``: a stage exception returns ``None``
    (``::test_exception_keeps_delivery``) and a bounce carries the D-3k record
    (``::test_bounce_record_and_text``).
    """
    try:
        refusal = check_before_send(
            halt=deps.runner.halt,
            tier=deps.tier,
            calibrating=False,
            pass_record=deps.pass_record,
            canonical_available=deps.canonical is not None,
            inference_in_flight=deps.runner.inference_in_flight,
        )
        halted = deps.runner.halt.latched or deps.runner.halt.flag_present()
        pre = precheck(
            first_stage_confirmed_to_human=first_stage_confirmed_to_human,
            head=head,
            etiquette_mode=etiquette_mode,
            canonical_available=deps.canonical is not None,
            halted=halted,
            tier_usable=refusal is None,
        )
        if pre is not None:
            return EtiquetteResult(pre)
        canonical = deps.canonical
        if canonical is None or not ask:
            # No ASK line to judge: deliver as before (row 4, unusable).
            return EtiquetteResult(
                EtiquetteDisposition(4, EtiquetteAction.DELIVER, False, "no_ask", False)
            )
        messages = build_messages(canonical, ask)
        outcome = await deps.runner.run(
            lambda: deps.infer(messages),
            tier=deps.tier,
            canonical_text=canonical.text,
            ask=ask,
            delivered=delivered,
        )
        disposition = after_stage(
            outcome, tierc_mode=deps.tierc_mode, etiquette_mode=etiquette_mode
        )
        if outcome.mismatch and not outcome.deadline_passed:
            # Own task, sent only once ``delivered`` is set (#799 Obj-1-3); never delays delivery.
            deps.runner.schedule_notification(outcome, after=delivered)
        if disposition.action is EtiquetteAction.BOUNCE and outcome.reply is not None:
            return EtiquetteResult(
                disposition,
                bounce_record(canonical, outcome.reply),
                bounce_text(canonical, outcome.reply),
            )
        return EtiquetteResult(disposition, log_fields(canonical))
    except Exception:
        logger.warning("etiquette stage failed; existing delivery kept", exc_info=True)
        return None
