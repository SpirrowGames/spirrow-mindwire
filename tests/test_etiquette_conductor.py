"""Conductor → run_tierc_hook etiquette arguments (Bohr msg-14357 step 2, items 4-5)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from spirrow_mindwire.conductor.core import Conductor


def _fake(mode: str, factory: Any = None) -> Any:
    fake: Any = SimpleNamespace(
        _etiquette_mode=mode, _etiquette_deps=factory, _etiquette_delivered=None
    )
    fake._release_etiquette_delivery = lambda **kw: Conductor._release_etiquette_delivery(
        fake, **kw
    )
    return fake


def _kwargs(mode: str, factory: Any = None) -> dict[str, Any]:
    out = Conductor._etiquette_hook_kwargs(_fake(mode, factory))
    if out:
        assert isinstance(out.pop("etiquette_delivered"), asyncio.Event)
    return out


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


def test_conductor_releases_delivery_signal() -> None:
    """#799 Obj-1-3: each hook call gets its own unset signal; the next call (the previous
    decision acted on) and the run's end set it."""
    fake = _fake("shadow")
    first = Conductor._etiquette_hook_kwargs(fake)["etiquette_delivered"]
    assert not first.is_set()
    second = Conductor._etiquette_hook_kwargs(fake)["etiquette_delivered"]
    assert first.is_set() and not second.is_set() and second is not first
    assert not first.aborted
    fake._release_etiquette_delivery()
    assert second.is_set() and not second.aborted and fake._etiquette_delivered is None
    third = Conductor._etiquette_hook_kwargs(fake)["etiquette_delivered"]
    fake._release_etiquette_delivery(aborted=True)
    assert third.is_set() and third.aborted


# --- #799 Obj-2-3: through a real ``Conductor.run()`` --------------------------------------------

_RUN_CASES = ["in_time", "late"]


def _run_with_mismatch(tmp_path: Any, timing: str, *, raise_exc: BaseException | None) -> Any:
    """Drive ``Conductor.run()``; the round calls the real :func:`run_tierc_hook` with the kwargs
    of ``_etiquette_hook_kwargs`` (the real call site's helper), whose factory yields mismatching
    :class:`EtiquetteDeps`, so the hook and :func:`run_etiquette` forward the signal
    (#799 Obj-3-2)."""
    from test_conductor_held_claim_kinds import _setup
    from test_conductor_held_claim_notice_wiring import _Fakes, _msg
    from test_etiquette_hook import ROSTER, RULES, _Client
    from test_etiquette_runner import ASK, CANON, WRONG, _response

    from spirrow_mindwire.adapters.decider_lexora import DeciderLexoraAdapter
    from spirrow_mindwire.decider.etiquette_canonical import CanonicalText
    from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
    from spirrow_mindwire.decider.etiquette_runner import EtiquetteRunner
    from spirrow_mindwire.decider.etiquette_stage import EtiquetteDeps
    from spirrow_mindwire.decider.hook import ThreadMessage, run_tierc_hook
    from spirrow_mindwire.value_objects import Role

    events: list[str] = []

    async def notify(text: str) -> None:
        events.append("recovery" if text.startswith("The run ended before") else "notify")

    conductor, handles = _setup()
    _Fakes([_msg("msg-10", "done\nNEXT: Bohr")]).install(conductor)
    runner = EtiquetteRunner(
        halt=EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json"),
        notify=notify,
        deadline_s=0.1 if timing == "late" else 0.5,
        notify_timeout_s=0.5,
    )

    async def infer(messages: list[dict[str, str]]) -> dict[str, Any]:
        if timing == "late":  # a backend that finishes despite the deadline's cancel request
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)
        return _response(lexora=WRONG)

    deps = EtiquetteDeps(
        tierc_mode="shadow",
        tier="light",
        runner=runner,
        infer=infer,
        canonical=CanonicalText("d" * 40, "sd", CANON),
        pass_record=PassRecord(tier="light", backend="light"),
    )
    conductor._etiquette_mode = "shadow"
    conductor._etiquette_deps = lambda: deps
    adapter = DeciderLexoraAdapter(tierc_mode="shadow", client_factory=_Client, rules=RULES)

    async def rounds(sessions: dict[str, Any]) -> Any:
        sessions.update(handles)
        conductor._last_role_post_id = "msg-10"
        await run_tierc_hook(
            adapter,
            thread_id="T",
            round_index=1,
            roster=ROSTER,
            messages=[
                ThreadMessage("m1", "Bohr", f"ASK: {ASK}\nTIER-C: goal\nNEXT: human", "human")
            ],
            stop="human",
            is_forced=False,
            target_role=None,
            spawn_blocked=False,
            naysayer_role=Role.NAYSAYER,
            author_requested_human=True,
            **Conductor._etiquette_hook_kwargs(conductor),
        )
        await asyncio.sleep(0.3)  # the late mismatch lands while the run is still going
        events.append("round_end")
        if raise_exc is not None:
            raise raise_exc
        return "outcome"

    async def finalize() -> None:
        events.append("stop_row")

    conductor._run_rounds = rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = finalize  # type: ignore[method-assign]

    async def main() -> Any:
        try:
            return await conductor.run()
        finally:
            await asyncio.sleep(0.1)  # let the notification task run before the loop closes

    if raise_exc is None:
        assert asyncio.run(main()) == "outcome"
    else:
        try:
            asyncio.run(main())
        except type(raise_exc) as exc:
            assert exc is raise_exc
        else:
            raise AssertionError("run() did not re-raise")
    assert runner.pending_tasks == 0
    return events


@pytest.mark.parametrize("timing", _RUN_CASES)
def test_run_final_turn_notifies_after_stop_row(tmp_path: Any, timing: str) -> None:
    """Final turn, normal end: the mismatch notification is sent only after the stop row."""
    events = _run_with_mismatch(tmp_path, timing, raise_exc=None)
    assert events == ["round_end", "stop_row", "notify"]


@pytest.mark.parametrize("timing", _RUN_CASES)
def test_run_raised_end_sends_only_recovery_notice(tmp_path: Any, timing: str) -> None:
    """Raised end: no stop row, and only the recovery notice is sent (the abort boundary)."""
    events = _run_with_mismatch(tmp_path, timing, raise_exc=RuntimeError("rounds failed"))
    assert events == ["round_end", "recovery"]
