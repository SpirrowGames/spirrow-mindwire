"""The D-3l calibration entry's lock, revoke and publish steps.

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-12909 D-3l steps 1-6,
Einstein msg-12910 A26 (log contention apart from other lock errors) and A28 (the lock file is
a fixed file and is never deleted; release is closing the descriptor).

The inference and scoring (steps 3-4) are not here; this module only brackets them. Pinned by
``tests/test_etiquette_calibration.py``: contention from another process is refused as busy
(``test_second_process_is_refused_as_busy``), another lock error is told apart from contention
(``test_lock_error_other_than_contention_is_its_own_refusal``), the lock file survives release
(``test_lock_file_is_kept_after_release``), a host without flock refuses to start
(``test_without_flock_calibration_does_not_start``), an absent record is a normal start and a
failed rename refuses to start (``test_revoke_*``), and publishing re-checks latch and flag
(``test_publish_*``).
"""

from __future__ import annotations

import contextlib
import errno
import importlib
import json
import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt

logger = logging.getLogger(__name__)

CALIBRATION_LOCK_FILENAME = "etiquette_calibration.lock"
CALIBRATION_RECORD_FILENAME = "etiquette_calibration.json"


class CalibrationRefusal(StrEnum):
    BUSY = "etiquette_calibration_busy"
    LOCK_ERROR = "etiquette_calibration_lock_error"
    FLOCK_UNAVAILABLE = "etiquette_calibration_flock_unavailable"
    REVOKE_FAILED = "etiquette_calibration_revoke_failed"


class CalibrationNotStartedError(Exception):
    def __init__(self, refusal: CalibrationRefusal, detail: str = "") -> None:
        super().__init__(f"{refusal}: {detail}" if detail else str(refusal))
        self.refusal = refusal


@contextlib.contextmanager
def calibration_lock(data_dir: Path) -> Iterator[None]:
    """Hold an exclusive non-blocking flock on the fixed lock file (steps 1 and 6)."""
    try:
        fcntl: Any = importlib.import_module("fcntl")
    except ImportError as exc:  # not the central Linux host (D-3h)
        raise CalibrationNotStartedError(CalibrationRefusal.FLOCK_UNAVAILABLE) from exc
    path = data_dir / CALIBRATION_LOCK_FILENAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                logger.info("etiquette calibration busy: another calibration holds the lock")
                raise CalibrationNotStartedError(CalibrationRefusal.BUSY) from exc
            # A26: unsupported filesystem / lock resources exhausted, kept apart from contention.
            logger.error("etiquette calibration lock error (not contention): %s", exc)
            raise CalibrationNotStartedError(CalibrationRefusal.LOCK_ERROR, str(exc)) from exc
        yield
    finally:
        os.close(fd)  # A28: release by closing; the file stays.


def revoke_previous_record(data_dir: Path, *, now: datetime | None = None) -> Path | None:
    """Step 2: rename an existing record aside; absent is a normal start."""
    record = data_dir / CALIBRATION_RECORD_FILENAME
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    target = record.with_name(f"{record.name}.revoked-{stamp}")
    try:
        os.rename(record, target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CalibrationNotStartedError(CalibrationRefusal.REVOKE_FAILED, str(exc)) from exc
    return target


def publish_record(data_dir: Path, halt: EtiquetteHalt, record: dict[str, object]) -> bool:
    """Step 5: re-check latch and flag immediately before publishing; tmp write + rename."""
    if halt.latched or halt.flag_present():
        return False
    final = data_dir / CALIBRATION_RECORD_FILENAME
    tmp = final.with_name(final.name + ".tmp")
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    os.replace(tmp, final)
    return True
