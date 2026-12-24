"""A refused session board claim is not a terminal stop and not a stall.

Thread: T-session-board-recover-without-claim-store (Bohr msg-11737 D-1, kept in msg-11739 and
msg-11741; Einstein's review of v3 sent it to implementation). Before this, a claim that did not
clear stopped the run on ``no_progress_to_human``, which head_skip parks until the head moves:
closing the blocking row did not resume the thread (msg-11730, five threads on 2026-12-09).

The conductor-side half (the stop reason, the stop line, and the resume on the same head after the
row ends) is in tests/test_conductor_session_board_wiring.py.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spirrow_mindwire.conductor.core import StopReason
from spirrow_mindwire.conductor.head_skip import (
    CLAIM_REFUSED_STOP_REASON,
    PERSON_TERMINAL_STOP_REASONS,
    TERMINAL_STOP_REASONS,
    Decision,
    Record,
    commit_launch,
    commit_terminal,
    decide,
)
from spirrow_mindwire.conductor.stall import STALL_THRESHOLD
from spirrow_mindwire.conductor.stop_kind import STOP_KIND_BY_STOP_REASON

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
_BODY = "go\n\nNEXT: Heisenberg"
_REPO = Path(__file__).resolve().parents[1]


def test_head_skip_names_the_conductor_value() -> None:
    assert StopReason.CLAIM_REFUSED.value == CLAIM_REFUSED_STOP_REASON == "claim_refused"


def test_claim_refused_is_not_terminal() -> None:
    assert CLAIM_REFUSED_STOP_REASON not in TERMINAL_STOP_REASONS
    parked = commit_terminal(reason="no_progress_to_human", head_msg_id="m1", record=None)
    assert parked.terminal_stop_reason == "no_progress_to_human"
    # A claim_refused outcome on the same head clears the park instead of keeping it.
    rec = commit_terminal(reason=CLAIM_REFUSED_STOP_REASON, head_msg_id="m1", record=parked)
    assert rec.terminal_stop_reason == "" and rec.terminal_head_msg_id == ""


def test_the_sweep_machine_park_list_leaves_claim_refused_out() -> None:
    text = (_REPO / "deploy" / "run-conductor-scheduled.ps1").read_text(encoding="utf-8")
    body = text[text.index("function Test-MachineParkReason") :]
    body = body[: body.index("\n}") + 2]
    listed = set(re.findall(r"'([a-z_]+)'", body))
    assert listed == set(TERMINAL_STOP_REASONS - PERSON_TERMINAL_STOP_REASONS)
    assert "claim_refused" not in listed


def test_claim_refused_launch_is_not_counted_toward_stall() -> None:
    record: Record | None = None
    now = _NOW
    for _ in range(STALL_THRESHOLD + 2):
        verdict = decide(
            now=now, head_msg_id="m1", head_body=_BODY, control_state="run", record=record
        )
        assert verdict.decision is Decision.LAUNCH
        record = commit_launch(
            now=now, head_msg_id="m1", verdict=verdict, control_state="run", prior_record=record
        )
        # The conductor sees this count: it never reaches the threshold on refused launches.
        assert record.launches_same_head == 1
        record = commit_terminal(reason=CLAIM_REFUSED_STOP_REASON, head_msg_id="m1", record=record)
        assert record.launches_same_head == 0
        now = now + timedelta(hours=2)  # past any backoff step
    assert record is not None
    # The backoff is kept: each refused launch is still an attempt.
    assert record.launch_attempts == STALL_THRESHOLD + 2


def test_refused_claim_takes_back_only_its_own_step() -> None:
    """Two silent launches on the head, then a third launch whose claim is refused. The launch
    decision has already counted that third launch (the fixture's 3 = two real launches plus the
    refused one's step); committing the refusal takes back only that step, so the count returns
    to the two real launches: a refusal neither adds to a real stall nor hides one."""
    base = Record(head_msg_id_at_launch="m1", launches_same_head=3)
    rec = commit_terminal(reason=CLAIM_REFUSED_STOP_REASON, head_msg_id="m1", record=base)
    assert rec.launches_same_head == 2
    # Other reasons leave the launch family alone, as before.
    for reason in ("no_progress_to_human", "human", "resume_retry", "hold"):
        other = commit_terminal(reason=reason, head_msg_id="m1", record=base)
        assert other.launches_same_head == 3
    # Never below zero (a record written before the field existed reads 0).
    zero = commit_terminal(reason=CLAIM_REFUSED_STOP_REASON, head_msg_id="m1", record=None)
    assert zero.launches_same_head == 0


def test_claim_refused_has_no_stalled_stop_kind() -> None:
    assert STOP_KIND_BY_STOP_REASON[StopReason.CLAIM_REFUSED] is None
