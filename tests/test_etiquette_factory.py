"""EtiquetteDepsFactory: per-tick canonical fetch, process-lifetime runner/halt (msg-14360)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
