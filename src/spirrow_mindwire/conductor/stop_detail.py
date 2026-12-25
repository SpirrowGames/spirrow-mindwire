"""``detail=`` vocabulary for ``conductor stopped:`` lines, and the notice policy per detail.

Thread: T-naysayer-go-to-implementer-stalls-without-stop-record. Sources: Bohr msg-11624 D1 (the
reason → detail table), msg-11626 (the six ``human`` details and the full D3 table), msg-13034
§2 (4b) (``no_handoff_to_human`` splits into ``missing`` / ``malformed``) and msg-13117 A1 / A2
with msg-13119 (``claim_refused`` is its own reason with one detail in RETRY_EVENT_ONLY;
``spawn_claim_refused`` is gone). Einstein gave the go on each.

This is the receiving side (PR-A): the tables exist so every ``StopReason`` has its details and
every detail has exactly one policy row before any producer emits one. The exhaustive tests in
``tests/test_stop_detail.py`` fail until a new ``StopReason`` or ``StopDetail`` is placed.
"""

from __future__ import annotations

import re
from enum import StrEnum

from .core import StopReason


class StopDetail(StrEnum):
    """Every value ``detail=`` may take on a ``conductor stopped:`` line."""

    # human (msg-11626 D1)
    EXPLICIT_HUMAN = "explicit_human"
    GUARD_I_REDIRECT = "guard_i_redirect"
    SPAWN_GAVE_UP = "spawn_gave_up"
    RUN_TIMEOUT = "run_timeout"
    LAUNCH_STAND_DOWN = "launch_stand_down"
    DISPATCH_PARKED = "dispatch_parked"
    # PR-gate stops (msg-13200 / msg-13209, Einstein go Round 17): split on whether this tick
    # already posted the reason as the stop's last msg.
    PR_GATE_ESCALATED = "pr_gate_escalated"
    PR_GATE_UNROUTED = "pr_gate_unrouted"
    # no_handoff_to_human (msg-13034 §2 (4b))
    MISSING = "missing"
    MALFORMED = "malformed"
    # no_progress_to_human (msg-13117 A1: spawn_claim_refused removed)
    DISPATCHED_SILENT = "dispatched_silent"
    # one detail each, named after the reason
    GO_GATE_TO_HUMAN = "go_gate_to_human"
    CLAIM_REFUSED = "claim_refused"
    NONE = "none"
    SELF_HANDOFF_TO_HUMAN = "self_handoff_to_human"
    STALLED_TO_HUMAN = "stalled_to_human"
    PREFLIGHT_REFUSED = "preflight_refused"
    ROUND_CAP = "round_cap"
    EMPTY_THREAD = "empty_thread"
    HOLD = "hold"
    CI_WAIT = "ci_wait"
    RESUME_RETRY = "resume_retry"
    SLICE_END = "slice_end"
    BUDGET_YIELD = "budget_yield"
    LEDGER_YIELD = "ledger_yield"
    BUDGET_CUT = "budget_cut"
    MERGE_WAIT = "merge_wait"
    OPERATOR_WORK_TO_HUMAN = "operator_work_to_human"
    ADAPTER_ERROR = "adapter_error"
    SUMMON_YIELD = "summon_yield"
    PR_SETTLED = "pr_settled"
    MALFORMED_HANDOFF = "malformed_handoff"
    UNSPAWNABLE_TARGET_TO_HUMAN = "unspawnable_target_to_human"


#: The flag any reason may carry when a relay write came back without a msg_id (msg-11624 D3).
#: Not a ``StopDetail``: it is added beside the detail, not instead of it.
RELAY_POST_FAILED = "relay_post_failed"

#: The exit code of a run whose NEW_NOTICE came back without a msg_id (msg-11624 D3). Free in
#: both ``loop_runner`` and the wrapper, so it takes the wrapper's generic non-zero path.
RELAY_POST_FAILED_EXIT_CODE = 16

#: What the wrapper copies from ``detail=`` (msg-11624 D1); anything else is not copied.
DETAIL_TOKEN_RE = re.compile(r"^[a-z_]{1,40}$")

_SD = StopDetail

DETAILS_BY_REASON: dict[StopReason, frozenset[StopDetail]] = {
    StopReason.HUMAN: frozenset(
        {
            _SD.EXPLICIT_HUMAN,
            _SD.GUARD_I_REDIRECT,
            _SD.SPAWN_GAVE_UP,
            _SD.RUN_TIMEOUT,
            _SD.LAUNCH_STAND_DOWN,
            _SD.DISPATCH_PARKED,
            _SD.PR_GATE_ESCALATED,
            _SD.PR_GATE_UNROUTED,
        }
    ),
    StopReason.NO_HANDOFF: frozenset({_SD.MISSING, _SD.MALFORMED}),
    StopReason.NO_PROGRESS: frozenset({_SD.DISPATCHED_SILENT}),
    StopReason.GO_GATE: frozenset({_SD.GO_GATE_TO_HUMAN}),
    StopReason.CLAIM_REFUSED: frozenset({_SD.CLAIM_REFUSED}),
    StopReason.SETTLED: frozenset({_SD.NONE}),
    StopReason.SELF_HANDOFF: frozenset({_SD.SELF_HANDOFF_TO_HUMAN}),
    StopReason.STALLED: frozenset({_SD.STALLED_TO_HUMAN}),
    StopReason.PREFLIGHT_REFUSED: frozenset({_SD.PREFLIGHT_REFUSED}),
    StopReason.ROUND_CAP: frozenset({_SD.ROUND_CAP}),
    StopReason.EMPTY: frozenset({_SD.EMPTY_THREAD}),
    StopReason.HOLD: frozenset({_SD.HOLD}),
    StopReason.CI_WAIT: frozenset({_SD.CI_WAIT}),
    StopReason.RESUME_RETRY: frozenset({_SD.RESUME_RETRY}),
    StopReason.SLICE_END: frozenset({_SD.SLICE_END}),
    StopReason.BUDGET_YIELD: frozenset({_SD.BUDGET_YIELD}),
    StopReason.LEDGER_YIELD: frozenset({_SD.LEDGER_YIELD}),
    StopReason.BUDGET_CUT: frozenset({_SD.BUDGET_CUT}),
    StopReason.MERGE_WAIT: frozenset({_SD.MERGE_WAIT}),
    StopReason.OPERATOR_WORK: frozenset({_SD.OPERATOR_WORK_TO_HUMAN}),
    StopReason.ADAPTER_ERROR: frozenset({_SD.ADAPTER_ERROR}),
    StopReason.SUMMON_YIELD: frozenset({_SD.SUMMON_YIELD}),
    StopReason.PR_SETTLED: frozenset({_SD.PR_SETTLED}),
    StopReason.MALFORMED_HANDOFF: frozenset({_SD.MALFORMED_HANDOFF}),
    StopReason.UNSPAWNABLE_TARGET: frozenset({_SD.UNSPAWNABLE_TARGET_TO_HUMAN}),
}


class NoticePolicy(StrEnum):
    """The five rows of the D3 table (msg-11626). Every row also emits ``conductor.stop_record``."""

    NEW_NOTICE = "new_notice"
    RETRY_EVENT_ONLY = "retry_event_only"
    EXISTING_POST = "existing_post"
    EXISTING_EXIT_NONZERO = "existing_exit_nonzero"
    HEAD_EXPLAINS = "head_explains"


_NP = NoticePolicy

NOTICE_POLICY: dict[StopDetail, NoticePolicy] = {
    # NEW_NOTICE; spawn_claim_refused removed by msg-13117 A4. PR_GATE_UNROUTED's notice is
    # posted by ConductorCore._pr_gate_stop, which reads this table.
    _SD.DISPATCHED_SILENT: _NP.NEW_NOTICE,
    _SD.ROUND_CAP: _NP.NEW_NOTICE,
    # msg-13200: a PR-gate stop with no confirmed explanation this tick gets its own notice.
    _SD.PR_GATE_UNROUTED: _NP.NEW_NOTICE,
    # RETRY_EVENT_ONLY; claim_refused added by msg-13117 A2 (its record is the stop line,
    # msg-13119).
    _SD.HOLD: _NP.RETRY_EVENT_ONLY,
    _SD.CI_WAIT: _NP.RETRY_EVENT_ONLY,
    _SD.RESUME_RETRY: _NP.RETRY_EVENT_ONLY,
    _SD.SLICE_END: _NP.RETRY_EVENT_ONLY,
    _SD.BUDGET_YIELD: _NP.RETRY_EVENT_ONLY,
    _SD.LEDGER_YIELD: _NP.RETRY_EVENT_ONLY,
    _SD.BUDGET_CUT: _NP.RETRY_EVENT_ONLY,
    _SD.SUMMON_YIELD: _NP.RETRY_EVENT_ONLY,
    _SD.PREFLIGHT_REFUSED: _NP.RETRY_EVENT_ONLY,
    _SD.CLAIM_REFUSED: _NP.RETRY_EVENT_ONLY,
    # EXISTING_POST
    _SD.GUARD_I_REDIRECT: _NP.EXISTING_POST,
    _SD.GO_GATE_TO_HUMAN: _NP.EXISTING_POST,
    _SD.SELF_HANDOFF_TO_HUMAN: _NP.EXISTING_POST,
    _SD.STALLED_TO_HUMAN: _NP.EXISTING_POST,
    _SD.UNSPAWNABLE_TARGET_TO_HUMAN: _NP.EXISTING_POST,
    _SD.MALFORMED_HANDOFF: _NP.EXISTING_POST,
    _SD.MERGE_WAIT: _NP.EXISTING_POST,
    _SD.PR_SETTLED: _NP.EXISTING_POST,
    _SD.SPAWN_GAVE_UP: _NP.EXISTING_POST,
    _SD.RUN_TIMEOUT: _NP.EXISTING_POST,
    _SD.LAUNCH_STAND_DOWN: _NP.EXISTING_POST,
    # EXISTING_EXIT_NONZERO
    _SD.ADAPTER_ERROR: _NP.EXISTING_EXIT_NONZERO,
    # HEAD_EXPLAINS; no_handoff_to_human's two details (msg-13034 §2 (4b)) keep its row.
    _SD.EXPLICIT_HUMAN: _NP.HEAD_EXPLAINS,
    _SD.OPERATOR_WORK_TO_HUMAN: _NP.HEAD_EXPLAINS,
    _SD.NONE: _NP.HEAD_EXPLAINS,
    _SD.MISSING: _NP.HEAD_EXPLAINS,
    _SD.MALFORMED: _NP.HEAD_EXPLAINS,
    _SD.EMPTY_THREAD: _NP.HEAD_EXPLAINS,
    _SD.DISPATCH_PARKED: _NP.HEAD_EXPLAINS,
    # msg-13200: the admission escalation / already-reviewed note is the stop's last msg.
    _SD.PR_GATE_ESCALATED: _NP.HEAD_EXPLAINS,
}


def default_detail(reason: StopReason) -> StopDetail | None:
    """The detail a caller may omit: the only one, or ``None`` when the reason has several."""
    details = DETAILS_BY_REASON[reason]
    if len(details) == 1:
        return next(iter(details))
    return None


__all__ = [
    "DETAILS_BY_REASON",
    "DETAIL_TOKEN_RE",
    "NOTICE_POLICY",
    "RELAY_POST_FAILED",
    "RELAY_POST_FAILED_EXIT_CODE",
    "NoticePolicy",
    "StopDetail",
    "default_detail",
]
