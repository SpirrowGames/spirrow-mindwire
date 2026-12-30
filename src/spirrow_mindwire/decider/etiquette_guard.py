"""The checks made before every etiquette inference is sent (D-3j), and the stop latch.

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-12907 D-3j (common conditions,
checked in order immediately before *each* send, never reused from the tick start; on a backend
mismatch: set the in-process latch first, then write the stop-flag file, then notify), D-3a''
(a tier outside the table is refused before sending, in calibration and production alike).

The latch is a plain attribute, so tripping it cannot fail; a stop-flag file that cannot be
written still leaves the latch set, so later sends in this process are refused. A flag written by
another process takes effect at the next send, because the file is looked at every time.
Pinned by ``tests/test_etiquette_guard.py``.
"""

from __future__ import annotations

import json
import logging
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from spirrow_mindwire.decider.etiquette_backend import TIER_BACKENDS

logger = logging.getLogger(__name__)

ETIQUETTE_HALT_FILENAME = "etiquette_halt.json"
"""The stop flag under ``<data_dir>/state/``, shared by calibration and production (D-3h)."""


class SendRefusal(StrEnum):
    """Why an etiquette inference was not sent, in D-3j's checking order."""

    HALTED_IN_PROCESS = "halted_in_process"
    HALT_FLAG_PRESENT = "halt_flag_present"
    UNKNOWN_TIER = "unknown_tier"
    NOT_ENABLED = "not_enabled"
    CANONICAL_UNAVAILABLE = "canonical_unavailable"
    INFERENCE_IN_FLIGHT = "inference_in_flight"


@dataclass(frozen=True)
class PassRecord:
    """A calibration pass. Only ``tier`` and ``backend`` decide enabling (D-3k)."""

    tier: str
    backend: str


class EtiquetteHalt:
    """The in-process latch (``_etiquette_halted``) plus the shared stop-flag file."""

    def __init__(self, flag_path: Path) -> None:
        self.flag_path = flag_path
        self._etiquette_halted = False

    @property
    def latched(self) -> bool:
        return self._etiquette_halted

    def flag_present(self) -> bool:
        # stat(), not exists(): exists() reports False for some errors (e.g. a regular file where
        # the ``state`` directory should be), which would fail open. Only genuine absence counts
        # as "no flag": no entry at the flag path (lstat, so a dangling link is not absence) and
        # the nearest existing ancestor entry is, or resolves to, a directory. Any other error is
        # halted. Pinned by tests/test_etiquette_guard.py::
        # test_fresh_instance_with_regular_file_blocker_is_halted, ::test_flag_stat_error_is_halted,
        # ::test_dangling_state_symlink_is_halted and ::test_dangling_flag_symlink_is_halted.
        try:
            self.flag_path.stat()
        except FileNotFoundError:
            try:
                self.flag_path.lstat()
            except FileNotFoundError:
                return not self._nearest_ancestor_is_dir()
            except OSError:
                return True
            return True  # an entry exists but does not resolve: a dangling link
        except OSError:
            return True
        return True

    def _nearest_ancestor_is_dir(self) -> bool:
        # Windows reports a regular-file ancestor as "not found" too, hence the walk. lstat finds
        # the nearest existing entry even when it is a dangling link; that entry must then
        # resolve (stat) to a directory.
        for ancestor in self.flag_path.parents:
            try:
                ancestor.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            try:
                st = ancestor.stat()
            except OSError:
                return False
            return stat.S_ISDIR(st.st_mode)
        return False

    def trip(self, reason: str) -> bool:
        """Latch first (cannot fail), then write the flag; return whether the file was written."""
        self._etiquette_halted = True
        try:
            self.flag_path.parent.mkdir(parents=True, exist_ok=True)
            self.flag_path.write_text(json.dumps({"reason": reason}), encoding="utf-8")
        except OSError as exc:
            logger.error("etiquette halt flag not written (latch is set): %s", exc)
            return False
        return True


def check_before_send(
    *,
    halt: EtiquetteHalt,
    tier: str,
    calibrating: bool,
    pass_record: PassRecord | None,
    canonical_available: bool,
    inference_in_flight: bool,
) -> SendRefusal | None:
    """D-3j's six conditions, top to bottom; ``None`` means the inference may be sent.

    Production needs a pass record equal to the table's ``{tier, backend}``; calibration needs
    the record to have been withdrawn already (D-3i').
    """
    if halt.latched:
        return SendRefusal.HALTED_IN_PROCESS
    if halt.flag_present():
        return SendRefusal.HALT_FLAG_PRESENT
    backend = TIER_BACKENDS.get(tier)
    if backend is None:
        return SendRefusal.UNKNOWN_TIER
    if calibrating:
        if pass_record is not None:
            return SendRefusal.NOT_ENABLED
    elif pass_record != PassRecord(tier=tier, backend=backend):
        return SendRefusal.NOT_ENABLED
    if not canonical_available:
        return SendRefusal.CANONICAL_UNAVAILABLE
    if inference_in_flight:
        return SendRefusal.INFERENCE_IN_FLIGHT
    return None
