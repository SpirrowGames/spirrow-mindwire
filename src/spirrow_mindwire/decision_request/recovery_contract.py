"""The one source of the composer-v4 recovery and refer-back enumerations.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.7 §1 (msg-12884)
and rev.9 A13/A14 (msg-12888): the recovery classes and their details are fixed here
and nowhere else. The sender (the sweep wrapper, via this package's CLI), the
receiver (Magickit's board, which keeps a fixture copied from a named commit of this
file) and the tests all read these constants. There is deliberately no separate
contract version number: Magickit's fixture records the mindwire commit SHA it was
copied from, and that SHA is the version (msg-12888, A14 adopted as proposed).

Nothing here posts, reads or decides anything; it is data.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum


class ReferBackKind(StrEnum):
    """Why a composer v4 answer sends the request back to the agents (rev.2 §1)."""

    MEANS_ONLY = "means_only"
    """The thread asks for a means; the goal it serves is quotable from the tail."""

    NEEDS_SUPPLEMENT = "needs_supplement"
    """A human decision is needed, but no recommendation can be supported from the tail."""


class RecoveryClass(StrEnum):
    """The three recovery classes (rev.7 §1). ``compose_stalled`` does not exist."""

    COMPOSE_FAILED = "compose_failed"
    REFER_POST_FAILED = "refer_post_failed"
    REFER_BACK_REJECTED = "refer_back_rejected"


class ComposeFailedDetail(StrEnum):
    """Why every one of the (at most three) composer attempts failed (rev.7 §0/§1)."""

    VALIDATION = "validation"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    ALREADY_REFERRED = "already_referred"
    AUTHOR_INELIGIBLE = "author_ineligible"
    EMERGENCY_STOP = "emergency_stop"
    MONTHLY_CAP = "monthly_cap"


class ReferPostFailedDetail(StrEnum):
    """How posting a refer-back failed (rev.7 §1, rev.10 §3 terminals)."""

    SEND_FAILED = "send_failed"
    POST_UNCONFIRMABLE = "post_unconfirmable"


class ReferBackRejectedDetail(StrEnum):
    """Why the Conductor refused a relay head (rev.6 §2 verdicts that reject)."""

    STALE = "stale"
    DUPLICATE = "duplicate"
    UNVERIFIABLE = "unverifiable"


RECOVERY_DETAILS: Mapping[RecoveryClass, tuple[str, ...]] = {
    RecoveryClass.COMPOSE_FAILED: tuple(d.value for d in ComposeFailedDetail),
    RecoveryClass.REFER_POST_FAILED: tuple(d.value for d in ReferPostFailedDetail),
    RecoveryClass.REFER_BACK_REJECTED: tuple(d.value for d in ReferBackRejectedDetail),
}
"""``recovery_class`` -> the ``recovery_detail`` values allowed with it."""


def is_valid_recovery(recovery_class: str, recovery_detail: str) -> bool:
    """True when ``(recovery_class, recovery_detail)`` is a pair the contract allows.

    Pinned by ``tests/test_recovery_contract.py::test_every_listed_pair_is_valid_and_no_other``.
    """
    try:
        cls = RecoveryClass(recovery_class)
    except ValueError:
        return False
    return recovery_detail in RECOVERY_DETAILS[cls]


def contract_snapshot() -> dict[str, list[str]]:
    """The whole contract as plain JSON-able data, in a stable order.

    This is what Magickit's fixture copies (together with the commit SHA it was taken
    from), so a comparison on either side is one equality check.
    """
    return {cls.value: list(RECOVERY_DETAILS[cls]) for cls in RecoveryClass}


__all__ = [
    "RECOVERY_DETAILS",
    "ComposeFailedDetail",
    "RecoveryClass",
    "ReferBackKind",
    "ReferBackRejectedDetail",
    "ReferPostFailedDetail",
    "contract_snapshot",
    "is_valid_recovery",
]
