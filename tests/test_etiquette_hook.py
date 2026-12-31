"""run_tierc_hook with the etiquette setting (msg-12901 D-3b; Bohr msg-14065 step 1)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from _tierc_fixture import TIERC_RULES_FIXTURE

from spirrow_mindwire.adapters.decider_lexora import DeciderLexoraAdapter
from spirrow_mindwire.decider.hook import ThreadMessage, run_tierc_hook
from spirrow_mindwire.decider.questions import (
    MATCHED_RULE_KEY,
    SHOULD_ASK_HUMAN_KEY,
    load_tierc_rules,
)
from spirrow_mindwire.decider.result import decision_result_to_dict
from spirrow_mindwire.value_objects import Role

RULES = load_tierc_rules(TIERC_RULES_FIXTURE)
ROSTER = {"Bohr": Role.PROPOSER, "Einstein": Role.NAYSAYER, "Heisenberg": Role.IMPLEMENTER}
LOGGER = "spirrow_mindwire.decider.hook"


class _Client:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        return {
            "answers": {
                SHOULD_ASK_HUMAN_KEY: {"noul": 0.9},
                MATCHED_RULE_KEY: {
                    "choice": "rule_2",
                    "probabilities": {"rule_2": 0.9},
                    "confidence": 0.8,
                },
            },
            "provider": "jev",
            "decision_id": "d-1",
            "latency_ms": 1,
        }

    async def aclose(self) -> None:
        return None


async def _run(
    caplog: pytest.LogCaptureFixture, *, ask: str = "a?", **kw: Any
) -> tuple[Any, list[str], int]:
    c = _Client()
    adapter = DeciderLexoraAdapter(tierc_mode="shadow", client_factory=lambda: c, rules=RULES)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        dr = await run_tierc_hook(
            adapter,
            thread_id="T",
            round_index=1,
            roster=ROSTER,
            messages=[
                ThreadMessage("m1", "Bohr", f"ASK: {ask}\nTIER-C: goal\nNEXT: human", "human")
            ],
            stop="human",
            is_forced=False,
            target_role=None,
            spawn_blocked=False,
            naysayer_role=Role.NAYSAYER,
            author_requested_human=True,
            **kw,
        )
    rows = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    return dr, rows, len(c.bodies)


def _norm(rows: list[str]) -> list[str]:
    # logged_at is now-dependent only through the default; strip nothing else.
    return [r for r in rows if not r.startswith("etiquette_precheck ")]


@pytest.mark.anyio
async def test_off_is_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 26, tzinfo=UTC)
    dr_default, rows_default, n_default = await _run(caplog, now=now)
    dr_off, rows_off, n_off = await _run(caplog, now=now, etiquette_mode="off")
    assert decision_result_to_dict(dr_off) == decision_result_to_dict(dr_default)
    assert rows_off == rows_default
    assert n_off == n_default == 1
    assert not any(r.startswith("etiquette_precheck ") for r in rows_off)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["shadow", "bounce"])
async def test_shadow_without_canonical_stops_at_row3(
    mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 26, tzinfo=UTC)
    dr_off, rows_off, _ = await _run(caplog, now=now)
    dr, rows, n = await _run(caplog, now=now, etiquette_mode=mode)
    # Same decision, same decider row, still only the first-stage call: no etiquette inference.
    assert decision_result_to_dict(dr) == decision_result_to_dict(dr_off)
    assert _norm(rows) == rows_off
    assert n == 1
    (pre,) = [r for r in rows if r.startswith("etiquette_precheck ")]
    assert " row=3 " in pre and "reason=canonical_unavailable" in pre and "action=deliver" in pre


@pytest.mark.anyio
async def test_stage_wired_logs_bounce_record(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    import json
    from datetime import UTC, datetime

    from spirrow_mindwire.decider.etiquette_canonical import CanonicalText
    from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
    from spirrow_mindwire.decider.etiquette_runner import EtiquetteRunner
    from spirrow_mindwire.decider.etiquette_stage import EtiquetteDeps

    canon = CanonicalText("d" * 40, "sd", "# T\n## 2. 手段の決め方\nbody\n")
    content = json.dumps({"verdict": "violates", "requirement": "2. 手段の決め方", "span": "a"})

    async def infer(messages: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "choices": [{"message": {"content": content}}],
            "lexora": {"backend": "light", "backend_type": "vllm"},
        }

    async def notify(text: str) -> None:
        return None

    deps = EtiquetteDeps(
        tierc_mode="bounce",
        tier="light",
        runner=EtiquetteRunner(halt=EtiquetteHalt(tmp_path / "halt.json"), notify=notify),
        infer=infer,
        canonical=canon,
        pass_record=PassRecord(tier="light", backend="light"),
    )
    now = datetime(2026, 12, 26, tzinfo=UTC)
    dr_off, rows_off, _ = await _run(caplog, now=now)
    dr, rows, n = await _run(caplog, now=now, etiquette_mode="bounce", etiquette=deps)
    # The hook stays an observer: same decision and decider row; the stage row carries D-3k.
    assert decision_result_to_dict(dr) == decision_result_to_dict(dr_off)
    assert [r for r in rows if not r.startswith("etiquette_")] == rows_off
    assert n == 1
    (st,) = [r for r in rows if r.startswith("etiquette_stage ")]
    rec = json.loads(st[len("etiquette_stage ") :])
    assert rec["row"] == 5 and rec["action"] == "bounce"
    # Record-only in PR-2b: a row-5 bounce with both settings on bounce suppresses no delivery.
    assert rec["delivery_suppressed"] == 0
    assert rec["etiquette_commit"] == canon.commit and rec["requirement"] == "2. 手段の決め方"
    # Obj-1-1: the bounce text, with its canonical reference, reaches the log.
    assert f"platform:question-etiquette@{canon.commit[:12]}" in rec["bounce_text"]


@pytest.mark.anyio
async def test_stage_log_is_one_json_object_span_cannot_forge_fields(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """#799 Obj-1-2: a span carrying field-like text and a control character cannot forge fields."""
    import json
    from datetime import UTC, datetime

    from spirrow_mindwire.decider.etiquette_canonical import CanonicalText
    from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
    from spirrow_mindwire.decider.etiquette_runner import EtiquetteRunner
    from spirrow_mindwire.decider.etiquette_stage import EtiquetteDeps

    span = "x delivery_suppressed=1 action=deliver\x07 row=1"
    canon = CanonicalText("e" * 40, "se", "# T\n## 2. 手段の決め方\nbody\n")
    content = json.dumps({"verdict": "violates", "requirement": "2. 手段の決め方", "span": span})

    async def infer(messages: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "choices": [{"message": {"content": content}}],
            "lexora": {"backend": "light", "backend_type": "vllm"},
        }

    async def notify(text: str) -> None:
        return None

    deps = EtiquetteDeps(
        tierc_mode="bounce",
        tier="light",
        runner=EtiquetteRunner(halt=EtiquetteHalt(tmp_path / "halt.json"), notify=notify),
        infer=infer,
        canonical=canon,
        pass_record=PassRecord(tier="light", backend="light"),
    )
    now = datetime(2026, 12, 26, tzinfo=UTC)
    _, rows, _ = await _run(
        caplog, ask=f"pick? {span}", now=now, etiquette_mode="bounce", etiquette=deps
    )
    (st,) = [r for r in rows if r.startswith("etiquette_stage ")]
    assert "\n" not in st and "\x07" not in st
    rec = json.loads(st[len("etiquette_stage ") :])
    assert rec["span"] == span
    assert rec["delivery_suppressed"] == 0 and rec["action"] == "bounce" and rec["row"] == 5
