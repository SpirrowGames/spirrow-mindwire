"""Run the etiquette second stage under its deadline, collect its tasks, notify (D-3c', D-3c''').

Spec: thread T-question-etiquette-obligations-and-jev —

* D-3c' (Bohr msg-12903): the stage (inference, backend check, D-3d checks) is its own
  ``asyncio`` task; delivery waits with ``asyncio.wait({task}, timeout=45)``, which returns at the
  deadline without waiting for the cancellation to finish. On timeout: ``task.cancel()`` is only
  requested, the request's verdict slot is closed, and the caller delivers once. A late result
  cannot write into the closed slot; it is logged as ``etiquette_late=<verdict>``. A backend
  mismatch found late still halts and notifies, without touching delivery.
* Notification (msg-12903, msg-12909 A24): sent after delivery as its own task with its own 30 s
  limit; it never delays delivery. Its text carries the three recovery steps.
* D-3c''' (msg-12907) with A22 (msg-12909) and A27 (msg-12910): the done-callback runs
  ``_etiquette_tasks.discard(task)``, then returns if ``task.cancelled()``, then takes
  ``task.exception()`` and logs it; only that last part is wrapped, in ``except Exception``.
  The cap is one unfinished **inference** task; notification tasks share the set but do not count.
* D-3j (msg-12907): on a mismatch the in-process latch is set first, then the flag file, then the
  notification — :meth:`EtiquetteHalt.trip` does the first two in that order.

Who reads the notification: a person (the operator who must clear the halt). Which surface reaches
them is the caller's ``notify`` callable; this module only bounds and schedules it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .etiquette_backend import BackendCheck, check_serving_backend
from .etiquette_guard import EtiquetteHalt
from .etiquette_verdict import CheckedReply, EtiquetteVerdict, check_reply

logger = logging.getLogger(__name__)

STAGE_DEADLINE_S = 45.0
"""The single outer deadline of the second stage (msg-12903 D-3c')."""

NOTIFY_TIMEOUT_S = 30.0
"""The notification task's own limit (msg-12903)."""


class DeliverySignal(asyncio.Event):
    """One hook call's delivery boundary, set once by the Conductor (#799 Obj-2-1).

    :meth:`delivered` marks the question as acted on; :meth:`abort` marks a run that ended
    (raised or cancelled) before it was. A waiting notification reads :attr:`aborted` once the
    signal is set; there is no timeout, so it is never sent before the boundary. Pinned by
    tests/test_etiquette_runner.py::test_notification_waits_for_delivery_signal and
    tests/test_etiquette_runner.py::test_aborted_delivery_sends_recovery_notice.
    """

    def __init__(self) -> None:
        super().__init__()
        self.aborted = False

    def delivered(self) -> None:
        self.set()

    def abort(self) -> None:
        if not self.is_set():
            self.aborted = True
        self.set()


"""How long a notification waits for its request's delivery signal before sending anyway.

The bound keeps a missed signal from losing the notification (#799 Obj-1-3); the halt is already
latched, so sending late is the fail-loud side."""

RECOVERY_STEPS = (
    "1. Find the cause: in the production Lexora config, check where light / heavy point.\n"
    "2. Remove the etiquette halt flag file.\n"
    "3. Restart the Conductor (the in-process latch clears on restart)."
)
"""The three recovery steps every mismatch notification carries (msg-12909 A24)."""

_INFERENCE_PREFIX = "etiquette-inference"
_NOTIFY_PREFIX = "etiquette-notify"


@dataclass
class StageOutcome:
    """What the stage produced for one request. ``deadline_passed`` means nothing in it applies."""

    reply: CheckedReply | None = None
    backend: BackendCheck | None = None
    error: str = ""
    deadline_passed: bool = False

    @property
    def mismatch(self) -> bool:
        return self.backend is not None and not self.backend.accepted

    @property
    def usable(self) -> bool:
        """Only a reply from the expected backend, inside the deadline, may affect delivery."""
        return (
            not self.deadline_passed
            and not self.error
            and self.backend is not None
            and self.backend.accepted
            and self.reply is not None
        )


@dataclass
class _Slot:
    """The request's verdict slot.

    ``closed`` is set when the caller stops waiting (the deadline passed, or the caller was
    cancelled); after that the done-callback owns the outcome. ``seen`` records that the
    done-callback already ran while the slot was open, so the caller owns it (#799 Obj-1-4).
    """

    closed: bool = False
    seen: bool = False


def reply_text(response: Mapping[str, Any]) -> str:
    """The assistant text of a non-streaming ``/v1/chat/completions`` response."""
    content = response["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        raise TypeError("content is not a string")
    return content


class EtiquetteRunner:
    """Owns the strong-reference task set and the halt for one Conductor process."""

    def __init__(
        self,
        *,
        halt: EtiquetteHalt,
        notify: Callable[[str], Awaitable[None]],
        deadline_s: float = STAGE_DEADLINE_S,
        notify_timeout_s: float = NOTIFY_TIMEOUT_S,
    ) -> None:
        self.halt = halt
        self._notify = notify
        self._deadline_s = deadline_s
        self._notify_timeout_s = notify_timeout_s
        self._etiquette_tasks: set[asyncio.Task[Any]] = set()

    @property
    def inference_in_flight(self) -> bool:
        """D-3j condition 6 / D-3c''' cap: an unfinished inference task exists.

        Notification tasks are not counted — pinned by
        ``tests/test_etiquette_runner.py::test_notification_does_not_count_toward_cap``.
        """
        return any(
            t.get_name().startswith(_INFERENCE_PREFIX) and not t.done()
            for t in self._etiquette_tasks
        )

    @property
    def pending_tasks(self) -> int:
        return len(self._etiquette_tasks)

    def _track(self, task: asyncio.Task[Any], on_done: Callable[[asyncio.Task[Any]], None]) -> None:
        self._etiquette_tasks.add(task)
        task.add_done_callback(on_done)

    def _collect(self, task: asyncio.Task[Any]) -> BaseException | None:
        """A27 order: discard, return if cancelled, then retrieve the exception."""
        self._etiquette_tasks.discard(task)
        if task.cancelled():
            return None
        try:
            exc = task.exception()
        except Exception:  # A22: never BaseException
            logger.exception("etiquette task exception could not be retrieved")
            return None
        if exc is not None:
            logger.warning("etiquette task %s ended with %r", task.get_name(), exc)
        return exc

    def _collect_notification(self, task: asyncio.Task[Any]) -> None:
        self._collect(task)

    async def run(
        self,
        infer: Callable[[], Awaitable[Mapping[str, Any]]],
        *,
        tier: str,
        canonical_text: str,
        ask: str,
        delivered: asyncio.Event | None = None,
    ) -> StageOutcome:
        """Run one second stage; return within the deadline whether or not the task finished.

        Delivery after this returns happens exactly once whatever the stage does — pinned by
        ``tests/test_etiquette_runner.py::test_deadline_returns_without_waiting_for_cancel``.
        """
        slot = _Slot()

        async def stage() -> StageOutcome:
            response = await infer()
            backend = check_serving_backend(response, tier)
            if not backend.accepted:
                # Latch first, then the flag file (D-3j); the notification follows delivery.
                self.halt.trip(f"etiquette_backend_mismatch:{backend.refusal}")
                return StageOutcome(backend=backend)
            reply = check_reply(reply_text(response), canonical_text=canonical_text, ask=ask)
            return StageOutcome(reply=reply, backend=backend)

        task = asyncio.create_task(stage(), name=f"{_INFERENCE_PREFIX}-{id(slot)}")

        def on_done(t: asyncio.Task[Any]) -> None:
            exc = self._collect(t)
            if not slot.closed:
                slot.seen = True
            if t.cancelled() or exc is not None or not slot.closed:
                return
            late = t.result()
            verdict = late.reply.verdict if late.reply is not None else "none"
            logger.info("etiquette_late=%s", verdict)
            if late.mismatch:
                logger.error("etiquette_backend_mismatch late=1")
                self.schedule_notification(late, after=delivered)

        self._track(task, on_done)
        try:
            done, _ = await asyncio.wait({task}, timeout=self._deadline_s)
        except asyncio.CancelledError:
            # The caller was cancelled (#799 Obj-1-4). Exactly one path collects the outcome:
            # if the done-callback already ran with the slot open, the result is handled here;
            # otherwise the slot closes and the done-callback's late branch handles it. Pinned by
            # tests/test_etiquette_runner.py::test_caller_cancel_pending_late_mismatch_notifies
            # and ::test_caller_cancel_after_done_mismatch_notifies.
            slot.closed = True
            if (
                slot.seen
                and not task.cancelled()
                and task.exception() is None
                and task.result().mismatch
            ):
                logger.error("etiquette_backend_mismatch caller_cancelled=1")
                self.schedule_notification(task.result(), after=delivered)
            raise
        if not done:
            task.cancel()  # requested only; not awaited
            slot.closed = True
            return StageOutcome(deadline_passed=True)
        if task.cancelled():
            return StageOutcome(error="cancelled")
        exc = task.exception()
        if exc is not None:
            return StageOutcome(error=type(exc).__name__)
        return task.result()

    def schedule_notification(
        self, outcome: StageOutcome, *, after: asyncio.Event | None = None
    ) -> None:
        """Send the mismatch notification as its own task, bounded by its own limit.

        With *after* (the request's delivery signal, set by the Conductor), the task first waits
        for it with no timeout, so the notification follows delivery (#799 Obj-1-3, Obj-2-1); an
        aborted boundary sends the recovery notice instead.
        Pinned by tests/test_etiquette_runner.py::test_notification_waits_for_delivery_signal and
        tests/test_etiquette_conductor.py::test_conductor_releases_delivery_signal.
        """
        backend = outcome.backend
        refusal = backend.refusal if backend is not None else None
        text = (
            "The question-etiquette second stage was halted: the response was not served by the "
            f"expected backend ({refusal}; reported backend={getattr(backend, 'backend', None)}, "
            f"type={getattr(backend, 'backend_type', None)}).\n" + RECOVERY_STEPS
        )

        async def send() -> None:
            body = text
            if after is not None:
                await after.wait()
                if getattr(after, "aborted", False):
                    body = (
                        "The run ended before the question was delivered; the halt below is "
                        "latched regardless.\n" + text
                    )
            await asyncio.wait_for(self._notify(body), timeout=self._notify_timeout_s)

        task = asyncio.create_task(send(), name=f"{_NOTIFY_PREFIX}-{id(outcome)}")
        self._track(task, self._collect_notification)


__all__ = [
    "NOTIFY_TIMEOUT_S",
    "RECOVERY_STEPS",
    "STAGE_DEADLINE_S",
    "DeliverySignal",
    "EtiquetteRunner",
    "EtiquetteVerdict",
    "StageOutcome",
    "reply_text",
]
