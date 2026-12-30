"""The pure selector (ADR-2026-10-09-23 D3, §7 (a)(c)(d)(e)(f)).

Remote executors are built directly as :class:`Executor` here: the config refuses a remote row
in unit 4a, but the selector is already the one unit 4c will run.
"""

from __future__ import annotations

from spirrow_mindwire.executor_pool import (
    Candidate,
    Dispatch,
    Executor,
    Ledger,
    Observation,
    Park,
    ProjectClones,
    Wait,
    implicit_ledger,
    select_executor,
)

NOW = 10_000.0
TTL = 120.0
TAG = "executor/v1.2.0"


def _clean(slots: int = 1) -> ProjectClones:
    return ProjectClones(slots_total=slots, leased=0, free_clean=slots, free_dirty=0)


def _dirty() -> ProjectClones:
    return ProjectClones(slots_total=1, leased=0, free_clean=0, free_dirty=1)


def _remote(name: str, caps: set[str], projects: set[str], wol: str | None = None) -> Executor:
    return Executor(
        name=name,
        transport="remote",
        capabilities=frozenset(caps),
        slots=1,
        projects=frozenset(projects),
        wol=wol,
    )


LOCAL = Executor(
    name="sg-tomtebo-01",
    transport="local",
    capabilities=frozenset(),
    slots=1,
    projects=frozenset({"spirrow-mindwire", "spirrow-playproof"}),
)
PROOF = _remote("sg-proof-dev-01", {"ue"}, {"spirrow-playproof"}, wol="aa:bb:cc:dd:ee:ff@gw")
PROOF2 = _remote("sg-proof-dev-02", {"ue"}, {"spirrow-playproof"})
POOL = Ledger(executors=(LOCAL, PROOF, PROOF2), implicit=False)


def _obs(
    name: str,
    *,
    age: float = 0.0,
    version: str | None = TAG,
    clones: dict[str, ProjectClones] | None = None,
    free: int = 1,
    reserved: bool = False,
    sync_failed: bool = False,
) -> Observation:
    return Observation(
        name=name,
        observed_at=NOW - age,
        free_slots=free,
        clones=clones if clones is not None else {"spirrow-playproof": _clean()},
        version=version,
        reserved=reserved,
        sync_failed=sync_failed,
    )


def _ue(**kw: object) -> Candidate:
    base: dict[str, object] = {
        "thread_id": "T-x",
        "project": "spirrow-playproof",
        "role": "implementer",
        "requires": frozenset({"ue"}),
    }
    base.update(kw)
    return Candidate(**base)  # type: ignore[arg-type]


def _select(
    cand: Candidate,
    obs: dict[str, Observation],
    *,
    ledger: Ledger = POOL,
    remote_enabled: bool = True,
) -> object:
    return select_executor(
        ledger,
        cand,
        obs,
        now=NOW,
        liveness_ttl_s=TTL,
        want_version=TAG,
        remote_enabled=remote_enabled,
    )


# --- §7 (d) / INV-0 -------------------------------------------------------------------------


def test_inv0_implicit_ledger_dispatches_a_requires_candidate_locally() -> None:
    ledger = implicit_ledger("sg-tomtebo-01")
    local_obs = Observation(
        name="sg-tomtebo-01",
        observed_at=NOW,
        free_slots=1,
        clones={"spirrow-playproof": _clean()},
    )
    out = select_executor(
        ledger,
        _ue(),
        {"sg-tomtebo-01": local_obs},
        now=NOW,
        liveness_ttl_s=None,
        want_version=None,
        remote_enabled=False,
    )
    assert isinstance(out, Dispatch)
    assert out.executor.name == "sg-tomtebo-01"
    assert out.executor.transport == "local"


def test_implicit_ledger_with_dirty_local_clone_waits_busy_not_park() -> None:
    ledger = implicit_ledger("h")
    obs = {"h": Observation(name="h", observed_at=NOW, free_slots=1, clones={"p": _dirty()})}
    out = select_executor(
        ledger,
        Candidate(thread_id="T", project="p", role="implementer"),
        obs,
        now=NOW,
        liveness_ttl_s=None,
        want_version=None,
        remote_enabled=False,
    )
    assert isinstance(out, Wait) and out.reason == "busy"


# --- static filters ------------------------------------------------------------------------


def test_requires_unsatisfied_by_any_ledger_row_parks() -> None:
    ledger = Ledger(executors=(LOCAL,), implicit=False)
    out = _select(_ue(), {}, ledger=ledger)
    assert isinstance(out, Park) and out.code == "executor.no_capable"


def test_non_implementer_never_goes_remote() -> None:
    out = _select(_ue(role="proposer"), {PROOF.name: _obs(PROOF.name)})
    assert isinstance(out, Park) and out.code == "executor.role_not_remote_capable"


def test_non_implementer_without_requires_runs_local() -> None:
    out = _select(_ue(role="naysayer", requires=frozenset()), {LOCAL.name: _obs(LOCAL.name)})
    assert isinstance(out, Dispatch) and out.executor is LOCAL


# --- design v2 §2: remote disabled never falls back to local --------------------------------


def test_remote_disabled_requires_candidate_waits_and_is_not_run_locally() -> None:
    out = _select(_ue(), {PROOF.name: _obs(PROOF.name)}, remote_enabled=False)
    assert isinstance(out, Wait) and out.reason == "remote_disabled"


def test_remote_disabled_local_capable_candidate_still_runs_local() -> None:
    out = _select(_ue(requires=frozenset()), {LOCAL.name: _obs(LOCAL.name)}, remote_enabled=False)
    assert isinstance(out, Dispatch) and out.executor is LOCAL


# --- §7 (f) --------------------------------------------------------------------------------


def test_f1_stale_report_selected_by_ledger_capabilities_and_woken_by_ledger_wol() -> None:
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    out = _select(_ue(), {PROOF.name: _obs(PROOF.name, age=TTL + 1)}, ledger=ledger)
    assert isinstance(out, Wait) and out.reason == "offline"
    assert out.wake == PROOF.name
    assert PROOF.name in out.detail


def test_f1_no_wol_in_ledger_wakes_nobody() -> None:
    ledger = Ledger(executors=(LOCAL, PROOF2), implicit=False)
    out = _select(_ue(), {}, ledger=ledger)
    assert isinstance(out, Wait) and out.reason == "offline" and out.wake is None


def test_f2_report_from_unknown_name_is_ignored_and_logged() -> None:
    out = _select(_ue(), {"sg-rogue": _obs("sg-rogue"), PROOF.name: _obs(PROOF.name)})
    assert isinstance(out, Dispatch) and out.executor is PROOF
    assert any("sg-rogue" in n and "not in the [executors] ledger" in n for n in out.notes)


def test_f3_report_without_the_ledger_project_excludes_that_pair_and_says_so() -> None:
    obs = {
        PROOF.name: _obs(PROOF.name, clones={}),
        PROOF2.name: _obs(PROOF2.name),
    }
    out = _select(_ue(), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF2
    assert any(PROOF.name in n and "no clone" in n for n in out.notes)


# --- §7 (a) --------------------------------------------------------------------------------


def test_a1_dirty_clone_is_excluded_and_another_executor_is_chosen() -> None:
    obs = {
        PROOF.name: _obs(PROOF.name, clones={"spirrow-playproof": _dirty()}),
        PROOF2.name: _obs(PROOF2.name),
    }
    out = _select(_ue(), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF2


def test_a2_hand_cleaned_clone_returns_on_the_next_report() -> None:
    dirty = {PROOF.name: _obs(PROOF.name, clones={"spirrow-playproof": _dirty()})}
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    assert isinstance(_select(_ue(), dirty, ledger=ledger), Wait)
    cleaned = {PROOF.name: _obs(PROOF.name)}
    out = _select(_ue(), cleaned, ledger=ledger)
    assert isinstance(out, Dispatch) and out.executor is PROOF


def test_a3_stale_clean_report_is_offline_not_dispatched() -> None:
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    out = _select(_ue(), {PROOF.name: _obs(PROOF.name, age=TTL + 0.5)}, ledger=ledger)
    assert isinstance(out, Wait) and out.reason == "offline"


def test_all_slots_leased_is_busy_not_dirty() -> None:
    leased = ProjectClones(slots_total=1, leased=1, free_clean=0, free_dirty=0)
    assert not leased.clone_dirty
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    out = _select(
        _ue(),
        {PROOF.name: _obs(PROOF.name, clones={"spirrow-playproof": leased}, free=0)},
        ledger=ledger,
    )
    assert isinstance(out, Wait) and out.reason == "busy"


def test_free_executor_slot_with_every_project_clone_leased_is_busy() -> None:
    leased = ProjectClones(slots_total=1, leased=1, free_clean=0, free_dirty=0)
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    out = _select(
        _ue(),
        {PROOF.name: _obs(PROOF.name, clones={"spirrow-playproof": leased}, free=1)},
        ledger=ledger,
    )
    assert isinstance(out, Wait) and out.reason == "busy"


def test_local_with_every_project_clone_leased_is_busy() -> None:
    ledger = implicit_ledger("h")
    leased = ProjectClones(slots_total=1, leased=1, free_clean=0, free_dirty=0)
    obs = {"h": Observation(name="h", observed_at=NOW, free_slots=1, clones={"p": leased})}
    out = select_executor(
        ledger,
        Candidate(thread_id="T", project="p", role="implementer"),
        obs,
        now=NOW,
        liveness_ttl_s=None,
        want_version=None,
        remote_enabled=False,
    )
    assert isinstance(out, Wait) and out.reason == "busy"


def test_local_without_observation_is_not_assumed_free() -> None:
    out = select_executor(
        implicit_ledger("h"),
        Candidate(thread_id="T", project="p", role="implementer"),
        {},
        now=NOW,
        liveness_ttl_s=None,
        want_version=None,
        remote_enabled=False,
    )
    assert isinstance(out, Wait) and out.reason == "busy"
    assert "h excluded: no observation this tick" in out.notes


def test_rank_caps_free_slots_by_free_clean_project_clones() -> None:
    two_slots_one_clean = ProjectClones(slots_total=2, leased=1, free_clean=1, free_dirty=0)
    obs = {
        PROOF.name: _obs(PROOF.name, free=3, clones={"spirrow-playproof": two_slots_one_clean}),
        PROOF2.name: _obs(PROOF2.name, free=2, clones={"spirrow-playproof": _clean(2)}),
    }
    out = _select(_ue(), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF2


# --- §7 (c) selection side -----------------------------------------------------------------


def test_c_old_version_is_no_version_match_with_versions_listed() -> None:
    ledger = Ledger(executors=(LOCAL, PROOF), implicit=False)
    out = _select(_ue(), {PROOF.name: _obs(PROOF.name, version="executor/v1.1.0")}, ledger=ledger)
    assert isinstance(out, Wait) and out.reason == "no_version_match"
    assert out.versions_seen == ("executor/v1.1.0",)
    assert "手元 executor/v1.1.0 / 依頼 executor/v1.2.0" in out.detail


def test_c_sync_failure_excludes_the_executor() -> None:
    obs = {
        PROOF.name: _obs(PROOF.name, sync_failed=True),
        PROOF2.name: _obs(PROOF2.name),
    }
    out = _select(_ue(), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF2


def test_c_matching_but_full_or_reserved_is_busy_not_version_mismatch() -> None:
    obs = {
        PROOF.name: _obs(PROOF.name, free=0),
        PROOF2.name: _obs(PROOF2.name, reserved=True),
    }
    out = _select(_ue(), obs)
    assert isinstance(out, Wait) and out.reason == "busy"


# --- §7 (e) / D3 ---------------------------------------------------------------------------


def test_stranded_on_is_a_must_not_a_preference() -> None:
    obs = {PROOF.name: _obs(PROOF.name, free=3), PROOF2.name: _obs(PROOF2.name)}
    out = _select(_ue(stranded_on=PROOF2.name), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF2


def test_stranded_on_offline_waits_offline_naming_it() -> None:
    obs = {PROOF.name: _obs(PROOF.name)}
    out = _select(_ue(stranded_on=PROOF2.name), obs)
    assert isinstance(out, Wait) and out.reason == "offline"
    assert f"stranded_on={PROOF2.name}" in out.detail


def test_d3_previous_executor_first_then_most_free_slots() -> None:
    obs = {
        PROOF.name: _obs(PROOF.name, free=1),
        PROOF2.name: _obs(PROOF2.name, free=2, clones={"spirrow-playproof": _clean(2)}),
    }
    assert _select(_ue(), obs).executor is PROOF2  # type: ignore[attr-defined]
    out = _select(_ue(last_executor=PROOF.name), obs)
    assert isinstance(out, Dispatch) and out.executor is PROOF


def test_role_may_run_remote_is_implementer_only() -> None:
    from spirrow_mindwire.executor_pool.select import role_may_run_remote

    assert role_may_run_remote("implementer")
    for role in ("proposer", "naysayer", "reviewer", "integrator", "human", ""):
        assert not role_may_run_remote(role)
