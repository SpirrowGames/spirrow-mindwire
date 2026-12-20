"""Run one composer attempt per call, keeping the request's ``compose-progress`` on disk.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.7 §0 (msg-12884),
ruling A (msg-12880). :mod:`.compose_attempts` holds the rules; this module puts them
around :func:`.cli.compose_once`:

* One call of :func:`compose_attempt` runs AT MOST ONE composer attempt. The sweep tick
  calls again for the next one, so a request ends within about "3 x deadline + tick
  slack" (rev.7 §0) and no single call blocks a tick for three deadlines.
* The record lives in ``<progress_dir>/<sha256(project, thread, last_msg_id)>.json``,
  written atomically (temp file + ``os.replace``) BEFORE the composer starts (state
  ``running``) and again when it returns.
* The caller builds the composer with its subprocess ceiling at most the attempt's
  deadline (the CLI does), so a composer timeout is the deadline being enforced and
  becomes ``failed/timeout``. A result that still arrives at or after the deadline is
  discarded (``late_result_discarded``) and the attempt is ``failed/timeout``.
* A ``running`` attempt found on disk belongs to an earlier call. Whether its process
  is still alive is judged from the pid and process start time stored next to the
  record (psutil); unknown means "wait for the deadline, then timeout" (rev.7 §0 B29).

The envelope it returns carries ``compose_progress`` in extras:

* ``done`` -- the attempt ended in ``ok`` or ``referred``; the envelope is that result.
* ``retry_pending`` -- the attempt failed and fewer than three have; no card.
* ``compose_failed`` -- the third attempt failed; ``recovery_class`` /
  ``recovery_detail`` name the recovery item (rev.7 §1).
* ``waiting`` -- an earlier call's attempt may still be running inside its deadline.
* ``already_done`` -- this request was resolved before; the composer is not run again,
  so it is never resolved twice.

Who reads this: the sweep wrapper. It does NOT pass ``--progress-dir`` yet, so nothing
here runs in production until the wrapper wiring lands (a later PR of this thread).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Callable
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
from spirrow_mindwire.decision_request.value_objects import (
    ComposerStatus,
    DecisionRequestEnvelope,
    DecisionRequestInput,
)

ProcessProbe = Callable[[dict[str, Any] | None], bool | None]
"""Owner record -> True (alive) / False (gone) / None (cannot tell)."""


def progress_path(progress_dir: Path, request: DecisionRequestInput) -> Path:
    key = "\n".join((request.project, request.thread_id, request.last_msg_id))
    return progress_dir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


def _load(path: Path) -> tuple[ComposeProgress, dict[str, Any] | None]:
    if not path.exists():
        return ComposeProgress(), None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return ComposeProgress.from_dict(raw["progress"]), raw.get("owner")


def _save(
    path: Path,
    request: DecisionRequestInput,
    progress: ComposeProgress,
    owner: dict[str, Any] | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "project": request.project,
        "thread_id": request.thread_id,
        "last_msg_id": request.last_msg_id,
        "owner": owner,
        "progress": progress.to_dict(),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=True, indent=1), encoding="utf-8")
    os.replace(tmp, path)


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


def compose_attempt(
    composer: DecisionRequestComposer,
    request: DecisionRequestInput,
    *,
    progress_dir: Path,
    run_once: Callable[[DecisionRequestComposer, DecisionRequestInput], DecisionRequestEnvelope],
    deadline: timedelta = DEFAULT_ATTEMPT_DEADLINE,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    probe: ProcessProbe = psutil_probe,
    owner: Callable[[], dict[str, Any] | None] = current_owner,
) -> DecisionRequestEnvelope:
    """Advance this request's attempts by at most one composer run (see module doc).

    Pinned by tests/test_attempt_runner.py (one test per ``compose_progress`` value).
    """
    path = progress_path(progress_dir, request)
    progress, stored_owner = _load(path)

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

    late = False
    if envelope.composer_status is ComposerStatus.TIMEOUT:
        progress = expire(progress, now=max(finished, cur.deadline_at))
    else:
        detail = (
            None
            if envelope.composer_status in (ComposerStatus.OK, ComposerStatus.REFERRED)
            else ComposeFailedDetail.VALIDATION
        )
        verdict = record_result(progress, attempt_token=token, now=finished, fail_detail=detail)
        progress = verdict.progress
        late = not verdict.accepted
    _save(path, request, progress, me)

    step = next_step(progress)
    if step is NextStep.DONE:
        return _with_extras(envelope, **_progress_extras(progress, "done"))
    state = "compose_failed" if step is NextStep.COMPOSE_FAILED else "retry_pending"
    extra = _progress_extras(progress, state)
    if late:
        extra["compose_late_result"] = LATE_RESULT_DISCARDED
    # A failed or late attempt never carries a card, whatever the composer returned.
    return dataclasses.replace(
        envelope,
        composer_status=(
            envelope.composer_status
            if envelope.composer_status not in (ComposerStatus.OK, ComposerStatus.REFERRED)
            else ComposerStatus.TIMEOUT
        ),
        output=None,
        tail_used=0,
        error=envelope.error or "composer result discarded: attempt deadline passed",
        extras={**envelope.extras, **extra},
    )


__all__ = [
    "ProcessProbe",
    "compose_attempt",
    "current_owner",
    "progress_path",
    "psutil_probe",
]
