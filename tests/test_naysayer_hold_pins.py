"""T-transient-naysayer-502-should-not-quarantine — pins between the Python half and the wrapper.

* D-2/D-3: the exit code the daemon uses for a transient naysayer hold is the one the sweep
  wrapper branches on (``$NaysayerBackendHeldExitCode``), and it is not shared with any other
  exit code.
* D-5: the ``MINDWIRE_LEXORA_FAILURE`` line the daemon prints classifies, in the stall-ledger's
  ``failure_class``, as ``lexora_<reason>`` — never ``unknown`` — and only when the marker opens a
  line, so a quoted copy of Lexora's prose inside another line never matches.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from spirrow_mindwire.lexora.hold import (
    KNOWN_REASONS,
    NAYSAYER_BACKEND_HELD_EXIT_CODE,
    NAYSAYER_HELD_PAYLOAD_MARKER,
    LexoraFailure,
    lexora_failure_line,
)
from spirrow_mindwire.stall_ledger.failure_class import (
    UNKNOWN_LABEL,
    classify_failure,
    known_labels,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SWEEP = _REPO_ROOT / "deploy" / "run-conductor-scheduled.ps1"
_HOLD_LIB = _REPO_ROOT / "deploy" / "lib" / "NaysayerHold.ps1"


def test_exit_16_is_the_wrappers_held_exit_code() -> None:
    from spirrow_mindwire.conductor.spawn_refused import SPAWN_REFUSED_BEFORE_START_EXIT_CODE

    assert NAYSAYER_BACKEND_HELD_EXIT_CODE == 16
    assert SPAWN_REFUSED_BEFORE_START_EXIT_CODE + 1 == NAYSAYER_BACKEND_HELD_EXIT_CODE
    sweep = _SWEEP.read_text(encoding="utf-8")
    m = re.search(r"^\$NaysayerBackendHeldExitCode\s*=\s*(\d+)\s*$", sweep, re.MULTILINE)
    assert m is not None and int(m.group(1)) == NAYSAYER_BACKEND_HELD_EXIT_CODE
    # The wrapper reads the payload row by the same marker the daemon prints.
    lib = _HOLD_LIB.read_text(encoding="utf-8")
    assert f"^{NAYSAYER_HELD_PAYLOAD_MARKER}" in lib


@pytest.mark.parametrize("reason", sorted(KNOWN_REASONS))
def test_lexora_failure_line_classifies_as_its_reason(reason: str) -> None:
    line = lexora_failure_line(LexoraFailure(status=502, reason=reason))  # type: ignore[arg-type]
    tail = "\n".join(
        [
            "Traceback (most recent call last):",
            "spirrow_mindwire.naysayer.preflight.PreflightError: preflight attestation failed",
            line,
        ]
    )
    assert classify_failure(tail) == f"lexora_{reason}"
    assert f"lexora_{reason}" in known_labels()


def test_lexora_label_needs_the_marker_at_line_start() -> None:
    line = lexora_failure_line(LexoraFailure(status=502, reason="quota_hold"))
    assert classify_failure("echo: " + line) == UNKNOWN_LABEL
    # Lexora's own prose with the token in it is not the marker line.
    prose = "naysayer codex unavailable (reason=quota_hold); this tier has no fallback (codex_only)"
    assert classify_failure(prose) == UNKNOWN_LABEL


def test_lexora_label_does_not_take_an_unknown_reason() -> None:
    tail = (
        'MINDWIRE_LEXORA_FAILURE {"hold_until": null, "lexora_reason": "quota_holdX", '
        '"status": 502}'
    )
    assert classify_failure(tail) == UNKNOWN_LABEL
