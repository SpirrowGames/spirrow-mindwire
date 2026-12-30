"""The composer-v4 recovery contract is exactly the enumeration the design fixed.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.7 §1 (msg-12884).
"""

from __future__ import annotations

from spirrow_mindwire.decision_request.recovery_contract import (
    RECOVERY_DETAILS,
    RecoveryClass,
    ReferBackKind,
    contract_snapshot,
    is_valid_recovery,
)

EXPECTED = {
    "compose_failed": [
        "validation",
        "timeout",
        "interrupted",
        "already_referred",
        "author_ineligible",
        "emergency_stop",
        "monthly_cap",
    ],
    "refer_post_failed": ["send_failed", "post_unconfirmable"],
    "refer_back_rejected": ["stale", "duplicate", "unverifiable"],
}


def test_snapshot_is_the_design_enumeration() -> None:
    assert contract_snapshot() == EXPECTED


def test_there_is_no_compose_stalled_class() -> None:
    assert "compose_stalled" not in {c.value for c in RecoveryClass}


def test_every_listed_pair_is_valid_and_no_other() -> None:
    all_details = {d for ds in RECOVERY_DETAILS.values() for d in ds}
    for cls in RecoveryClass:
        for detail in all_details:
            assert is_valid_recovery(cls.value, detail) is (detail in EXPECTED[cls.value])
    assert not is_valid_recovery("compose_stalled", "timeout")
    assert not is_valid_recovery("compose_failed", "")


def test_refer_back_kinds() -> None:
    assert {k.value for k in ReferBackKind} == {"means_only", "needs_supplement"}
