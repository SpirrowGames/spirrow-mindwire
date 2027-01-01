"""EtiquetteDepsFactory: per-tick canonical fetch, process-lifetime runner/halt (msg-14360)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_canonical import CanonicalPerTick, CanonicalText
from spirrow_mindwire.decider.etiquette_factory import (
    EtiquetteDepsFactory,
    canonical_fetch,
    load_pass_record,
)
from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
from spirrow_mindwire.decider.etiquette_runner import EtiquetteRunner
from spirrow_mindwire.question_etiquette import DocUnavailable, LoadedDoc

_TEXT = CanonicalText(commit="c" * 40, sha256="s" * 64, text="# etiquette")


async def _notify(text: str) -> None:
    return None


async def _infer(messages: list[dict[str, str]]) -> dict[str, Any]:
    raise AssertionError("factory must not infer")


def _factory(tmp_path: Path, fetch: Any, tick: list[int], infer: Any = _infer) -> Any:
    runner = EtiquetteRunner(halt=EtiquetteHalt(tmp_path / "halt.json"), notify=_notify)
    return EtiquetteDepsFactory(
        tierc_mode="bounce",
        tier="light",
        runner=runner,
        canonical=CanonicalPerTick(fetch),
        infer=infer,
        pass_record=lambda: None,
        tick_key=lambda: tick[0],
    )


def test_one_fetch_per_tick_on_success(tmp_path: Path) -> None:
    calls: list[int] = []

    def fetch() -> CanonicalText:
        calls.append(1)
        return _TEXT

    tick = [1]
    f = _factory(tmp_path, fetch, tick)
    assert [f().canonical for _ in range(3)] == [_TEXT] * 3
    assert len(calls) == 1
    tick[0] = 2
    f()
    assert len(calls) == 2


def test_failed_fetch_shared_within_tick(tmp_path: Path) -> None:
    calls: list[int] = []

    def fetch() -> CanonicalText | None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("clone gone")
        return _TEXT

    tick = [1]
    f = _factory(tmp_path, fetch, tick)
    assert [f().canonical for _ in range(3)] == [None] * 3
    assert len(calls) == 1
    tick[0] = 2
    assert f().canonical == _TEXT
    assert len(calls) == 2


def test_runner_and_halt_survive_calls(tmp_path: Path) -> None:
    f = _factory(tmp_path, lambda: _TEXT, [1])
    first = f()
    first.runner.halt.trip("test")
    second = f()
    assert second.runner is first.runner
    assert second.runner.halt.latched


def test_no_infer_gives_none_without_fetch(tmp_path: Path) -> None:
    calls: list[int] = []

    def fetch() -> CanonicalText:
        calls.append(1)
        return _TEXT

    f = _factory(tmp_path, fetch, [1], infer=None)
    assert f() is None
    assert calls == []


def test_canonical_fetch_maps_unavailable_to_none() -> None:
    class _Src:
        def __init__(self, value: Any) -> None:
            self.value = value

        def load_text(self) -> Any:
            return self.value

    assert canonical_fetch(_Src(DocUnavailable("no clone")))() is None  # type: ignore[arg-type]
    doc = LoadedDoc(commit="c" * 40, sha256="s" * 64, via="clone", text="t")
    assert canonical_fetch(_Src(doc))() == CanonicalText("c" * 40, "s" * 64, "t")  # type: ignore[arg-type]


def test_load_pass_record(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_calibration import CALIBRATION_RECORD_FILENAME

    assert load_pass_record(tmp_path) is None
    p = tmp_path / CALIBRATION_RECORD_FILENAME
    p.write_text("not json", encoding="utf-8")
    assert load_pass_record(tmp_path) is None
    p.write_text(json.dumps({"tier": "light"}), encoding="utf-8")
    assert load_pass_record(tmp_path) is None
    p.write_text(json.dumps({"tier": "light", "backend": "b"}), encoding="utf-8")
    assert load_pass_record(tmp_path) == PassRecord("light", "b")


# --- lexora_infer through a fake transport (Bohr msg-14517 / msg-14519 / msg-14522) ---------

_CANON = CanonicalText("d" * 40, "sd", "# T\n## 2. 手段の決め方\nbody\n")
_VIOLATES = json.dumps({"verdict": "violates", "requirement": "2. 手段の決め方", "span": "a"})
_HEAD = "ASK: a\nTIER-C: goal\nNEXT: human"


def _client(calls: list[int], body: Any = None, *, error: bool = False) -> Any:
    import httpx

    from spirrow_mindwire.lexora.client import LexoraClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if error:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json=body)

    return LexoraClient("http://lexora.test", transport=httpx.MockTransport(handler))


def _ok_body(backend: str = "light") -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": _VIOLATES}}],
        "lexora": {"backend": backend, "backend_type": "vllm"},
    }


async def _stage(
    tmp_path: Path, client: Any, *, pass_record: PassRecord | None, trip: bool = False
) -> Any:
    from spirrow_mindwire.decider.etiquette_factory import lexora_infer
    from spirrow_mindwire.decider.etiquette_stage import run_etiquette

    halt = EtiquetteHalt(tmp_path / "halt.json")
    if trip:
        halt.trip("test")
    f = EtiquetteDepsFactory(
        tierc_mode="bounce",
        tier="light",
        runner=EtiquetteRunner(halt=halt, notify=_notify),
        canonical=CanonicalPerTick(lambda: _CANON),
        infer=lexora_infer(client, tier="light"),
        pass_record=lambda: pass_record,
        tick_key=lambda: 1,
    )
    deps = f()
    assert deps is not None
    return await run_etiquette(
        deps,
        etiquette_mode="bounce",
        first_stage_confirmed_to_human=True,
        head=_HEAD,
        ask="a",
    )


_PASS = PassRecord(tier="light", backend="light")


@pytest.mark.anyio
async def test_lexora_infer_accepted_response_is_used(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

    calls: list[int] = []
    result = await _stage(tmp_path, _client(calls, _ok_body()), pass_record=_PASS)
    assert calls == [1]
    assert result.disposition.row == 5
    assert result.disposition.action is EtiquetteAction.BOUNCE


@pytest.mark.anyio
async def test_lexora_infer_backend_mismatch_delivers(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

    calls: list[int] = []
    result = await _stage(tmp_path, _client(calls, _ok_body("deep")), pass_record=_PASS)
    assert calls == [1]
    assert result.disposition.action is EtiquetteAction.DELIVER


@pytest.mark.anyio
async def test_lexora_infer_transport_error_delivers(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

    calls: list[int] = []
    result = await _stage(tmp_path, _client(calls, error=True), pass_record=_PASS)
    assert calls == [1]
    assert result.disposition.action is EtiquetteAction.DELIVER


@pytest.mark.anyio
async def test_no_pass_record_makes_no_call(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

    calls: list[int] = []
    result = await _stage(tmp_path, _client(calls, _ok_body()), pass_record=None)
    assert calls == []
    assert result.disposition.action is EtiquetteAction.DELIVER


@pytest.mark.anyio
async def test_halt_tripped_with_pass_record_makes_no_call(tmp_path: Path) -> None:
    from spirrow_mindwire.decider.etiquette_table import EtiquetteAction

    calls: list[int] = []
    result = await _stage(tmp_path, _client(calls, _ok_body()), pass_record=_PASS, trip=True)
    assert calls == []
    assert result.disposition.action is EtiquetteAction.DELIVER


# --- the production builder (#799 Obj-1-6 fix_cut / Obj-1-7) ------------------------------------


@pytest.mark.parametrize(("tier", "calibrated"), [("", False), ("light", False), ("light", True)])
def test_production_builder_never_wires_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str, calibrated: bool
) -> None:
    """``build_etiquette_deps_factory(settings)`` gives ``None`` (row 3) for every tier setting.

    Empty tier, a tier without a calibration record, and a tier with one: none reaches Lexora or
    the canonical source, and the modes come from the same settings object.
    """
    from spirrow_mindwire.config import MindwireSettings
    from spirrow_mindwire.decider.etiquette_calibration import CALIBRATION_RECORD_FILENAME
    from spirrow_mindwire.lexora.client import LexoraClient
    from spirrow_mindwire.loop_runner import build_etiquette_deps_factory
    from spirrow_mindwire.question_etiquette import CanonicalDocSource

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("production builder reached an external surface")

    monkeypatch.setattr(LexoraClient, "chat_completion_raw", boom)
    monkeypatch.setattr(CanonicalDocSource, "load_text", boom)
    settings = MindwireSettings.model_validate(
        {
            "paths": {"data_dir": str(tmp_path)},
            "decider": {"tierc": {"mode": "bounce", "etiquette": "bounce", "etiquette_tier": tier}},
        }
    )
    if calibrated:
        (tmp_path / CALIBRATION_RECORD_FILENAME).write_text(
            json.dumps({"tier": "light", "backend": "light"}), encoding="utf-8"
        )
    f = build_etiquette_deps_factory(settings)
    assert f._tierc_mode == settings.decider.tierc.mode == "bounce"
    assert f._tier == tier
    assert f._infer is None
    assert f() is None


_LIST_FENCE = "- ```python\n  # Example\n  ```\n\n## Actual requirement\n"


_CONT_FENCE = (
    "- Example\n    ```python\n  # Fabricated requirement\n  ```\n\n## Actual requirement\n"
)


_CONT2_FENCE = (
    "- Example\n  ```python\n  example()\n\n## Actual requirement\n\n"
    "```\n# Fabricated requirement\n```\n"
)


@pytest.mark.parametrize("text", [_LIST_FENCE, _CONT_FENCE, _CONT2_FENCE])
def test_unsupported_canonical_is_unavailable(text: str) -> None:
    """#799 Obj-2-2 / 3-1 / 4-1: a fence inside a list item, or on a list continuation line, makes
    the canonical unavailable (row 3), so neither the code line nor the heading is classified."""

    class _Src:
        def load_text(self) -> Any:
            return LoadedDoc(commit="c" * 40, sha256="s" * 64, via="clone", text=text)

    assert canonical_fetch(_Src())() is None  # type: ignore[arg-type]
