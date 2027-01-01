"""run_etiquette: D-3b rows 1-6 through EtiquetteRunner (msg-12901, msg-12907; Bohr msg-14357)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_canonical import CanonicalText
from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
from spirrow_mindwire.decider.etiquette_runner import EtiquetteRunner
from spirrow_mindwire.decider.etiquette_stage import EtiquetteDeps, run_etiquette
from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

CANON = CanonicalText("c" * 40, "sc", "# T\n## 2. 手段の決め方\nbody\n")
ASK = "フレーム数か実時間か、どちらで測りますか"
HEAD = f"ASK: {ASK}\nTIER-C: goal\nNEXT: human"
GOOD = {"backend": "light", "backend_type": "vllm"}


def response(verdict: str, requirement: str = "", span: str = "") -> dict[str, Any]:
    content = json.dumps({"verdict": verdict, "requirement": requirement, "span": span})
    return {"choices": [{"message": {"content": content}}], "lexora": GOOD}


async def _notify(text: str) -> None:
    return None


def deps(
    tmp_path: Path,
    reply: dict[str, Any] | Exception,
    *,
    tierc_mode: str = "bounce",
    canonical: CanonicalText | None = CANON,
    calls: list[int] | None = None,
) -> EtiquetteDeps:
    async def infer(messages: list[dict[str, str]]) -> dict[str, Any]:
        if calls is not None:
            calls.append(1)
        if isinstance(reply, Exception):
            raise reply
        return reply

    halt = EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")
    return EtiquetteDeps(
        tierc_mode=tierc_mode,
        tier="light",
        runner=EtiquetteRunner(halt=halt, notify=_notify, deadline_s=1.0),
        infer=infer,
        canonical=canonical,
        pass_record=PassRecord(tier="light", backend="light"),
    )


async def _go(d: EtiquetteDeps, mode: str = "bounce", confirmed: bool = True) -> Any:
    return await run_etiquette(
        d, etiquette_mode=mode, first_stage_confirmed_to_human=confirmed, head=HEAD, ask=ASK
    )


@pytest.mark.anyio
async def test_bounce_record_and_text(tmp_path: Path) -> None:
    r = await _go(deps(tmp_path, response("violates", "2. 手段の決め方", "どちらで測りますか")))
    assert r.disposition.row == 5 and r.disposition.action is EtiquetteAction.BOUNCE
    assert r.record["etiquette_commit"] == CANON.commit
    assert r.record["requirement"] == "2. 手段の決め方"
    assert r.record["span"] == "どちらで測りますか"
    assert r.bounce_text is not None and f"@{CANON.commit[:12]}" in r.bounce_text


@pytest.mark.anyio
async def test_shadow_violation_delivers_with_fields(tmp_path: Path) -> None:
    d = deps(tmp_path, response("violates", "2. 手段の決め方", "どちらで測りますか"))
    r = await _go(d, mode="shadow")
    assert r.disposition.action is EtiquetteAction.DELIVER and r.bounce_text is None
    assert r.record["etiquette_commit"] == CANON.commit


@pytest.mark.anyio
async def test_no_canonical_stops_at_row3_without_inference(tmp_path: Path) -> None:
    calls: list[int] = []
    r = await _go(deps(tmp_path, response("conforms"), canonical=None, calls=calls))
    assert r.disposition.row == 3 and calls == []


@pytest.mark.anyio
async def test_not_confirmed_is_row1_without_inference(tmp_path: Path) -> None:
    calls: list[int] = []
    r = await _go(deps(tmp_path, response("conforms"), calls=calls), confirmed=False)
    assert r.disposition.row == 1 and calls == []


@pytest.mark.anyio
async def test_exception_keeps_delivery(tmp_path: Path) -> None:
    d = deps(tmp_path, response("conforms"))
    object.__setattr__(d, "runner", None)  # any failure inside the stage
    assert await _go(d) is None


@pytest.mark.anyio
async def test_infer_error_delivers(tmp_path: Path) -> None:
    r = await _go(deps(tmp_path, RuntimeError("down")))
    assert r.disposition.action is EtiquetteAction.DELIVER
