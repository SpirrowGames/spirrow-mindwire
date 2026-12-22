"""Building the ledger (ADR-2026-10-09-23 D1, §7 (d); design v1 §2 load checks)."""

from __future__ import annotations

import pytest

from spirrow_mindwire.config import ExecutorConfig
from spirrow_mindwire.executor_pool import LedgerError, build_ledger


def test_no_executors_builds_the_implicit_ledger() -> None:
    ledger = build_ledger({}, hostname="sg-tomtebo-01", sweep_projects=["p", "q"])
    assert ledger.implicit
    (only,) = ledger.executors
    assert only.name == "sg-tomtebo-01"
    assert only.transport == "local"
    assert only.slots == 1
    assert only.wol is None
    assert only.satisfies(frozenset({"ue", "anything"}))
    assert only.serves("whatever")


def test_explicit_local_must_be_this_machine() -> None:
    with pytest.raises(LedgerError, match="Conductor's own machine"):
        build_ledger(
            {"sg-other": ExecutorConfig(projects=("p",))},
            hostname="sg-tomtebo-01",
            sweep_projects=["p"],
        )


def test_local_name_match_ignores_case() -> None:
    ledger = build_ledger(
        {"sg-tomtebo-01": ExecutorConfig(projects=("p",))},
        hostname="SG-TOMTEBO-01",
        sweep_projects=["p"],
    )
    assert not ledger.implicit


def test_sweep_project_served_by_nobody_is_refused() -> None:
    with pytest.raises(LedgerError, match=r"\['q'\]"):
        build_ledger(
            {"sg-tomtebo-01": ExecutorConfig(projects=("p",))},
            hostname="sg-tomtebo-01",
            sweep_projects=["p", "q"],
        )


def test_explicit_empty_capabilities_satisfy_only_empty_requires() -> None:
    ledger = build_ledger(
        {"sg-tomtebo-01": ExecutorConfig(projects=("p",))},
        hostname="sg-tomtebo-01",
        sweep_projects=["p"],
    )
    local = ledger.local
    assert local is not None
    assert local.satisfies(frozenset())
    assert not local.satisfies(frozenset({"ue"}))


def test_remote_row_with_two_projects_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    ledger = build_ledger(
        {
            "sg-tomtebo-01": ExecutorConfig(projects=("p",)),
            "sg-proof-dev-01": ExecutorConfig(transport="remote", projects=("p", "q")),
            "sg-voxel-dev-01": ExecutorConfig(transport="remote", projects=("q",)),
        },
        hostname="sg-tomtebo-01",
        sweep_projects=["p", "q"],
    )
    assert ledger.get("sg-proof-dev-01") is None
    remote = ledger.get("sg-voxel-dev-01")
    assert remote is not None and remote.transport == "remote"
    assert "exactly one project" in caplog.text


def test_project_served_only_by_a_dropped_remote_row_is_refused() -> None:
    with pytest.raises(LedgerError, match=r"\['q'\]"):
        build_ledger(
            {
                "sg-tomtebo-01": ExecutorConfig(projects=("p",)),
                "sg-proof-dev-01": ExecutorConfig(transport="remote", projects=("p", "q")),
            },
            hostname="sg-tomtebo-01",
            sweep_projects=["p", "q"],
        )
