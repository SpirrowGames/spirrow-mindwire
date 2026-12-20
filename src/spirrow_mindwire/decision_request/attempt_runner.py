"""Run one composer attempt per call, keeping the request's ``compose-progress`` on disk.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.7 §0 (msg-12884),
ruling A (msg-12880). :mod:`.compose_attempts` holds the rules; this module puts them
around :func:`.cli.compose_once`:

* One call of :func:`compose_attempt` runs AT MOST ONE composer attempt. The sweep tick
  calls again for the next one, so a request ends within about "3 x deadline + tick
  slack" (rev.7 §0) and no single call blocks a tick for three deadlines.
* The record lives in ``<progress_dir>/<sha256(project, thread, last_msg_id)>.json``,
  written atomically (a temp file of its own per write + ``os.replace``) BEFORE the
  composer starts (state ``running``) and again when it returns.
* Every read-transition-write runs under an OS lock on ``<record>.lock`` (PR #720 gate
  round 1, Obj-1-1), so two calls for one request cannot both claim an attempt. The lock
  is NOT held while the composer runs; when it returns, the record is read again under
  the lock and the result is taken only if its ``attempt_token`` is still the current
  running attempt (:func:`.compose_attempts.record_result`). The OS drops the lock when
  its holder dies.
* A taken success is written in the SAME write as its ``done`` transition, envelope
  included (Obj-1-2), and a later call for that request returns that stored envelope
  again (``already_done``) instead of composing: a crash between the write and the
  caller's delivery loses nothing, and the request still resolves once. Delivery is
  therefore at-least-once; the receiver keys the card on the envelope's ``signature``.
* A refer-back is ``done`` only when ``referral_eligibility`` says it can be posted;
  otherwise the attempt fails with the detail it returns (Obj-1-3).
* The caller builds the composer with its subprocess ceiling at most the attempt's
  deadline (the CLI does), so a composer timeout is the deadline being enforced and
  becomes ``failed/timeout``. A result that still arrives at or after the deadline is
  discarded (``late_result_discarded``) and the attempt is ``failed/timeout``.
* A ``running`` attempt found on disk belongs to an earlier call. Whether its process
  is still alive is judged from the pid and process start time stored next to the
  record (psutil); unknown means "wait for the deadline, then timeout" (rev.7 §0 B29).

The envelope it returns carries ``compose_progress`` in extras:

* ``done`` -- the attempt ended in ``ok`` or a postable ``referred``; the envelope is
  that result.
* ``retry_pending`` -- the attempt failed and fewer than three have; no card.
* ``compose_failed`` -- the third attempt failed; ``recovery_class`` /
  ``recovery_detail`` name the recovery item (rev.7 §1).
* ``waiting`` -- an earlier call's attempt may still be running inside its deadline.
* ``already_done`` -- this request was resolved before; the composer is not run again,
  and the stored result is returned again.

A result that is not taken (late, stale token, or an ineligible refer-back) carries no
card and none of the refer-back extras (:data:`.v4_answer.REFER_BACK_EXTRAS_KEYS`), so
it cannot be read as a result (Obj-1-5).

Who reads this: the sweep wrapper. It does NOT pass ``--progress-dir`` yet, so nothing
here runs in production until the wrapper wiring lands (a later PR of this thread).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.decision_request.compose_attempts import (
    DEFAULT_ATTEMPT_DEADLINE,
    LATE_RESULT_DISCARDED,
    ComposeProgress,
    NextStep,
    expire,
    final_fail_detail,
    next_step,
    record_result,
    recover_after_restart,
    start_attempt,
)
from spirrow_mindwire.decision_request.ports import DecisionRequestComposer
from spirrow_mindwire.decision_request.recovery_contract import (
    ComposeFailedDetail,
    RecoveryClass,
)
from spirrow_mindwire.decision_request.v4_answer import REFER_BACK_EXTRAS_KEYS
from spirrow_mindwire.decision_request.value_objects import (
    ComposerStatus,
    DecisionRequestEnvelope,
    DecisionRequestInput,
)

ProcessProbe = Callable[[dict[str, Any] | None], bool | None]
"""Owner record -> True (alive) / False (gone) / None (cannot tell)."""

ReferralEligibility = Callable[[DecisionRequestEnvelope], ComposeFailedDetail | None]
"""A ``referred`` envelope -> None when it can be posted, else the ineligibility detail
(``already_referred`` / ``author_ineligible`` / ``emergency_stop`` / ``monthly_cap``)."""

_INELIGIBLE = frozenset(
    {
        ComposeFailedDetail.ALREADY_REFERRED,
        ComposeFailedDetail.AUTHOR_INELIGIBLE,
        ComposeFailedDetail.EMERGENCY_STOP,
        ComposeFailedDetail.MONTHLY_CAP,
    }
)

_LOCK_POLL_SECONDS = 0.05


def progress_path(progress_dir: Path, request: DecisionRequestInput) -> Path:
    key = "\n".join((request.project, request.thread_id, request.last_msg_id))
    return progress_dir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


@contextmanager
def _request_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive OS lock on ``<path>.lock`` (blocking). Released on exit, and by
    the OS if the holder dies. Pinned by
    tests/test_attempt_runner.py::test_concurrent_calls_claim_one_attempt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with open(lock_path, "a+b") as fh:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(_LOCK_POLL_SECONDS)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load(
    path: Path,
) -> tuple[ComposeProgress, dict[str, Any] | None, dict[str, Any] | None]:
    """(progress, owner, stored result envelope JSON). Call under :func:`_request_lock`."""
    if not path.exists():
        return ComposeProgress(), None, None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return ComposeProgress.from_dict(raw["progress"]), raw.get("owner"), raw.get("result")


def _save(
    path: Path,
    request: DecisionRequestInput,
    progress: ComposeProgress,
    owner: dict[str, Any] | None,
    result: dict[str, Any] | None = None,
) -> None:
    """Write the record atomically through a temp file of this write's own. Call under
    :func:`_request_lock`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "project": request.project,
        "thread_id": request.thread_id,
        "last_msg_id": request.last_msg_id,
        "owner": owner,
        "progress": progress.to_dict(),
        "result": result,
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(body, ensure_ascii=True, indent=1))
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def current_owner() -> dict[str, Any] | None:
    """This process's pid and start time, so a later call can tell it is gone."""
    try:
        import psutil

        return {"pid": os.getpid(), "create_time": psutil.Process().create_time()}
    except Exception:
        return None


def psutil_probe(owner: dict[str, Any] | None) -> bool | None:
    """Alive when a process with the stored pid AND start time exists; gone when the
    pid is free or now belongs to another process; None when it cannot be told."""
    if not owner or "pid" not in owner or "create_time" not in owner:
        return None
    try:
        import psutil

        if not psutil.pid_exists(int(owner["pid"])):
            return False
        return bool(psutil.Process(int(owner["pid"])).create_time() == owner["create_time"])
    except Exception:
        return None


def _with_extras(envelope: DecisionRequestEnvelope, **extra: str) -> DecisionRequestEnvelope:
    merged = dict(envelope.extras)
    merged.update(extra)
    return dataclasses.replace(envelope, extras=merged)


def _no_card(
    request: DecisionRequestInput, composer: DecisionRequestComposer, error: str, **extra: str
) -> DecisionRequestEnvelope:
    return DecisionRequestEnvelope(
        project=request.project,
        thread_id=request.thread_id,
        signature=f"{request.stop_reason}:{request.last_msg_id}",
        composed_at=datetime.now(UTC).isoformat(),
        composer_status=ComposerStatus.ERROR,
        identity_used=composer.identity_name,
        last_msg_id=request.last_msg_id,
        stop_reason=request.stop_reason,
        rounds=request.rounds,
        tail_requested=request.tail_requested,
        tail_used=0,
        omitted_count=request.omitted_count,
        output=None,
        error=error,
        extras=dict(extra),
    )


def _progress_extras(progress: ComposeProgress, state: str) -> dict[str, str]:
    out = {"compose_progress": state, "compose_attempts": str(len(progress.attempts))}
    cur = progress.current
    if cur is not None:
        out["compose_attempt_token"] = cur.attempt_token
        if cur.fail_detail is not None:
            out["compose_fail_detail"] = cur.fail_detail.value
    if state == "compose_failed":
        out["recovery_class"] = RecoveryClass.COMPOSE_FAILED.value
        out["recovery_detail"] = final_fail_detail(progress).value
    return out


def _not_taken(
    envelope: DecisionRequestEnvelope, *, error: str | None, extra: dict[str, str]
) -> DecisionRequestEnvelope:
    """The envelope of a result that was not taken: no card, no refer-back payload.

    A composer result that was a card or a refer-back gets status ``timeout`` (late) or
    ``error`` (ineligible) and a fresh ``error`` text; a result that was already a
    failure keeps its own status and text. Execution telemetry (cost, model, duration)
    is kept. Pinned by tests/test_attempt_runner.py::test_late_referral_carries_no_referral
    and tests/test_attempt_runner.py::test_ineligible_referral_fails_the_attempt.
    """
    was_result = envelope.composer_status in (ComposerStatus.OK, ComposerStatus.REFERRED)
    kept = {k: v for k, v in envelope.extras.items() if k not in REFER_BACK_EXTRAS_KEYS}
    kept.update(extra)
    status = envelope.composer_status
    if was_result:
        status = ComposerStatus.TIMEOUT if error is None else ComposerStatus.ERROR
    return dataclasses.replace(
        envelope,
        composer_status=status,
        output=None,
        tail_used=0,
        error=(
            (error or "composer result discarded: attempt deadline passed")
            if was_result
            else (envelope.error or "composer failed")
        ),
        extras=kept,
    )


def compose_attempt(
    composer: DecisionRequestComposer,
    request: DecisionRequestInput,
    *,
    progress_dir: Path,
    run_once: Callable[[DecisionRequestComposer, DecisionRequestInput], DecisionRequestEnvelope],
    referral_eligibility: ReferralEligibility,
    deadline: timedelta = DEFAULT_ATTEMPT_DEADLINE,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    probe: ProcessProbe = psutil_probe,
    owner: Callable[[], dict[str, Any] | None] = current_owner,
) -> DecisionRequestEnvelope:
    """Advance this request's attempts by at most one composer run (see module doc).

    Pinned by tests/test_attempt_runner.py (one test per ``compose_progress`` value).
    """
    path = progress_path(progress_dir, request)
    with _request_lock(path):
        progress, stored_owner, stored_result = _load(path)

        if next_step(progress) is NextStep.WAIT:
            settled = recover_after_restart(progress, now=now(), process_alive=probe(stored_owner))
            if settled != progress:
                progress = settled
                _save(path, request, progress, stored_owner)

        step = next_step(progress)
        if step is NextStep.WAIT:
            return _no_card(
                request,
                composer,
                "an earlier composer attempt may still be running",
                **_progress_extras(progress, "waiting"),
            )
        if step is NextStep.DONE:
            if stored_result is not None:
                return _with_extras(
                    DecisionRequestEnvelope.from_json(stored_result),
                    **_progress_extras(progress, "already_done"),
                )
            return _no_card(
                request,
                composer,
                "this request was already resolved by an earlier attempt",
                **_progress_extras(progress, "already_done"),
            )
        if step is NextStep.COMPOSE_FAILED:
            return _no_card(
                request,
                composer,
                "all composer attempts failed",
                **_progress_extras(progress, "compose_failed"),
            )

        me = owner()
        progress = start_attempt(progress, now=now(), deadline=deadline)
        _save(path, request, progress, me)
        cur = progress.current
        assert cur is not None
        token = cur.attempt_token

    envelope = run_once(composer, request)
    finished = now()

    ineligible: ComposeFailedDetail | None = None
    if envelope.composer_status is ComposerStatus.REFERRED:
        ineligible = referral_eligibility(envelope)
        if ineligible is not None and ineligible not in _INELIGIBLE:
            raise ValueError(f"not a refer-back ineligibility detail: {ineligible!r}")

    taken = False
    with _request_lock(path):
        # Read again: another call may have settled this attempt while the composer ran.
        progress, stored_owner, stored_result = _load(path)
        cur = progress.current
        if envelope.composer_status is ComposerStatus.TIMEOUT:
            if cur is not None and cur.attempt_token == token:
                progress = expire(progress, now=max(finished, cur.deadline_at))
        else:
            if envelope.composer_status is ComposerStatus.OK:
                detail = None
            elif envelope.composer_status is ComposerStatus.REFERRED:
                detail = ineligible
            else:
                detail = ComposeFailedDetail.VALIDATION
            verdict = record_result(progress, attempt_token=token, now=finished, fail_detail=detail)
            progress = verdict.progress
            taken = verdict.accepted and detail is None
        step = next_step(progress)
        if taken and step is NextStep.DONE:
            result = _with_extras(envelope, **_progress_extras(progress, "done"))
            _save(path, request, progress, me, result.to_json())
            return result
        _save(path, request, progress, stored_owner, stored_result)

    if step is NextStep.DONE:
        state = "already_done"  # another call resolved it; this result is not taken
    elif step is NextStep.COMPOSE_FAILED:
        state = "compose_failed"
    elif step is NextStep.WAIT:
        state = "waiting"
    else:
        state = "retry_pending"
    extra = _progress_extras(progress, state)
    late = envelope.composer_status in (ComposerStatus.OK, ComposerStatus.REFERRED) and (
        ineligible is None
    )
    if late:
        extra["compose_late_result"] = LATE_RESULT_DISCARDED
    error = f"refer-back not posted: {ineligible.value}" if ineligible is not None else None
    # A failed, late or ineligible attempt never carries a card or a refer-back.
    return _not_taken(envelope, error=error, extra=extra)


__all__ = [
    "ProcessProbe",
    "ReferralEligibility",
    "compose_attempt",
    "current_owner",
    "progress_path",
    "psutil_probe",
]
