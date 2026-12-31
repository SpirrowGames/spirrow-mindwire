"""Conductor → run_tierc_hook etiquette arguments (Bohr msg-14357 step 2, items 4-5)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from spirrow_mindwire.conductor.core import Conductor


def _kwargs(mode: str, factory: Any = None) -> dict[str, Any]:
    fake: Any = SimpleNamespace(_etiquette_mode=mode, _etiquette_deps=factory)
    return Conductor._etiquette_hook_kwargs(fake)


def test_conductor_off_passes_develop_call() -> None:
    # Nothing new reaches the hook, so its call (and so its decision and rows) is develop's; the
    # hook side of that equality is tests/test_etiquette_hook.py::test_off_is_unchanged.
    assert _kwargs("off") == {}
    assert _kwargs("off", lambda: object()) == {}


def test_conductor_non_off_without_factory_passes_mode_only() -> None:
    assert _kwargs("shadow") == {"etiquette_mode": "shadow", "etiquette": None}


def test_conductor_factory_error_is_row3() -> None:
    def boom() -> Any:
        raise OSError("canonical fetch down")

    assert _kwargs("bounce", boom) == {"etiquette_mode": "bounce", "etiquette": None}


def test_conductor_passes_factory_result() -> None:
    sentinel = object()
    assert _kwargs("shadow", lambda: sentinel)["etiquette"] is sentinel


def test_conductor_off_never_calls_factory() -> None:
    calls: list[int] = []

    def factory() -> Any:
        calls.append(1)
        return object()

    assert _kwargs("off", factory) == {}
    assert calls == []
