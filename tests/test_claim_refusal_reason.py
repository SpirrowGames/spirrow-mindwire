"""T-stall-ledger-shows-symptoms-not-roots PR-A (Bohr msg-12955 item 3, msg-12957 Obj-2-5).

A launch whose session board claim did not clear stops on ``claim_refused`` (not terminal). The
stop line names every holder with its class, the sweep records the refusal in ``head_skip.json``
(``terminal_claim_refusal``), and the stop board says why the thread cannot start and what to do,
choosing the safe step when the holders disagree. The refusal never outlives the run it
describes and is only read while it is on the thread's current head.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.core import _claim_holders_token
from spirrow_mindwire.conductor.head_skip import (
    Decision,
    Record,
    Verdict,
    commit_launch,
    commit_observation,
    commit_terminal,
    record_from_json,
    record_to_json,
)
from spirrow_mindwire.conductor.session_board import ClaimVerdict, SessionClaim
from spirrow_mindwire.stall_ledger.reasons import (
    StateFiles,
    claim_refusal_finding,
    explain_thread,
)
from spirrow_mindwire.stall_ledger.scope import LoopScope

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "head_skip_decide.py"
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
SCOPE = LoopScope((), ())
A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"


def _cli() -> Any:
    spec = importlib.util.spec_from_file_location("_claim_refusal_cli", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _claim(holders: tuple[str, ...], classes: tuple[str, ...]) -> SessionClaim:
    return SessionClaim(
        verdict=ClaimVerdict.DUPLICATE,
        cc_session_uuid="ffffffff-0000-4000-8000-00000000000f",
        thread_id="T-x",
        identity="Heisenberg",
        mindwire_session_id="secret-token",
        holders=holders,
        holder_classes=classes,
    )


def _refusal(verdict: str, holders: list[tuple[str, str]], head: str = "msg-7") -> dict[str, Any]:
    return {
        "verdict": verdict,
        "holders": [{"uuid": u, "class": c} for u, c in holders],
        "head_msg_id": head,
    }


def _launch(prior: Record | None, head: str = "msg-7") -> Record:
    verdict = Verdict(
        decision=Decision.LAUNCH,
        reason="test",
        token="heisenberg",
        token_raw="Heisenberg",
        progressed=True,
        attempts_before=0,
        attempts_after=1,
        delay=timedelta(0),
        eligible_at=NOW,
    )
    return commit_launch(
        now=NOW, head_msg_id=head, verdict=verdict, control_state="", prior_record=prior
    )


# --- conductor stop line ----------------------------------------------------------------------


def test_stop_line_carries_every_holder_with_its_class() -> None:
    claim = _claim((B, A), ("local_dead", "local_alive"))
    token = _claim_holders_token(claim)
    assert token == f"{B}:local_dead,{A}:local_alive"
    assert "secret-token" not in str(token)
    assert " " not in str(token)
    # A holder with no class reads unknown; no holder → no field at all.
    assert _claim_holders_token(_claim((A, B), ("local_dead",))) == (f"{A}:local_dead,{B}:unknown")
    assert _claim_holders_token(_claim((), ())) is None


# --- head_skip record ---------------------------------------------------------------------------


def test_refusal_is_set_and_cleared_with_the_outcome() -> None:
    refused = commit_terminal(
        reason="claim_refused",
        head_msg_id="msg-7",
        record=_launch(None),
        claim_refusal={"verdict": "duplicate", "holders": [{"uuid": A, "class": "local_dead"}]},
    )
    assert refused.terminal_claim_refusal == _refusal("duplicate", [(A, "local_dead")])
    # An observation (the backoff DEFER) carries it, and it survives the JSON round trip.
    observed = commit_observation(now=NOW, head_msg_id="msg-7", token="Heisenberg", record=refused)
    assert observed.terminal_claim_refusal == refused.terminal_claim_refusal
    assert record_from_json(record_to_json(observed)) == observed
    # The next launch drops it: its own outcome replaces it.
    assert _launch(observed).terminal_claim_refusal is None
    # Any other outcome clears it, even a refusal payload passed with another reason.
    for reason in ("no_progress_to_human", "human", ""):
        after = commit_terminal(
            reason=reason,
            head_msg_id="msg-7",
            record=refused,
            claim_refusal={"verdict": "duplicate", "holders": []},
        )
        assert after.terminal_claim_refusal is None
    # A claim_refused run that named no verdict records nothing.
    assert (
        commit_terminal(reason="claim_refused", head_msg_id="msg-7", record=refused)
    ).terminal_claim_refusal is None


def test_a_record_written_before_the_field_reads_none_and_serialises_as_before() -> None:
    old = record_to_json(Record())
    assert "terminal_claim_refusal" not in old
    loaded = record_from_json(old)
    assert loaded is not None and loaded.terminal_claim_refusal is None


def test_commit_terminal_payload_keeps_only_closed_vocabulary(tmp_path: Path) -> None:
    cli = _cli()
    parse = cli._claim_refusal_from_payload
    assert parse({"claim_verdict": "duplicate", "claim_holders": f"{A}:local_dead,{B}:weird"}) == {
        "verdict": "duplicate",
        "holders": [{"uuid": A, "class": "local_dead"}, {"uuid": B, "class": "unknown"}],
    }
    assert parse({"claim_verdict": "stale_read"}) == {"verdict": "stale_read", "holders": []}
    assert parse({"claim_verdict": "Dup licate"}) is None
    assert parse({}) is None
    # Only the refusal members of ClaimVerdict: a well-formed but unknown token, a bare
    # underscore, and ``clear`` (not a refusal) are all rejected.
    assert parse({"claim_verdict": "made_up"}) is None
    assert parse({"claim_verdict": "_"}) is None
    assert parse({"claim_verdict": "clear"}) is None
    for verdict in ("duplicate", "stale_read", "undeclared", "unreadable"):
        assert parse({"claim_verdict": verdict}) == {"verdict": verdict, "holders": []}
    # A malformed identifier never drops the holder: it is kept as ``?`` with its class.
    kept = parse({"claim_verdict": "duplicate", "claim_holders": "bad uuid:local_dead, :x"})
    assert kept == {
        "verdict": "duplicate",
        "holders": [{"uuid": "?", "class": "local_dead"}, {"uuid": "?", "class": "unknown"}],
    }
    # Through the CLI's own apply path.
    state = tmp_path / "head_skip.json"
    record = cli._apply_commit_terminal(
        state_path=state,
        payload={
            "thread_id": "T-x",
            "reason": "claim_refused",
            "head_msg_id": "msg-7",
            "claim_verdict": "duplicate",
            "claim_holders": f"{A}:local_alive",
        },
    )
    assert record.terminal_claim_refusal == _refusal("duplicate", [(A, "local_alive")])


# --- stop board reason -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("holders", "code"),
    [
        ([(A, "local_dead"), (B, "local_alive")], "park_claim_dup_alive"),
        ([(A, "local_alive"), (B, "unknown")], "park_claim_dup_alive"),
        ([(A, "local_dead"), (B, "unknown")], "park_claim_dup_unknown"),
        ([], "park_claim_dup_unknown"),
        ([(A, "local_dead"), (B, "local_dead")], "park_claim_dup_dead"),
        ([(A, "local_dead")], "park_claim_dup_dead"),
    ],
)
def test_holder_mix_picks_the_safe_step(holders: list[tuple[str, str]], code: str) -> None:
    head = {"last_msg_id": "msg-7"}
    got = claim_refusal_finding(_refusal("duplicate", holders), head)
    assert got is not None and got.code == code
    # The order the board listed the holders in changes nothing.
    flipped = claim_refusal_finding(_refusal("duplicate", list(reversed(holders))), head)
    assert flipped == got


def test_every_holder_is_named_sorted_by_uuid() -> None:
    got = claim_refusal_finding(
        _refusal("duplicate", [(C, "local_dead"), (A, "local_alive"), (B, "unknown")]),
        {"last_msg_id": "msg-7"},
    )
    assert got is not None
    assert got.params["holders"] == f"{A}: local_alive、{B}: unknown、{C}: local_dead"


def test_a_verdict_other_than_duplicate_is_not_called_a_duplicate() -> None:
    got = claim_refusal_finding(_refusal("stale_read", []), {"last_msg_id": "msg-7"})
    assert got is not None and got.code == "park_claim_other"
    assert "stale_read" in str(got.params["verdict"])


def test_refusal_on_another_head_is_not_used() -> None:
    refusal = _refusal("duplicate", [(A, "local_dead")], head="msg-7")
    assert claim_refusal_finding(refusal, {"last_msg_id": "msg-8"}) is None
    assert claim_refusal_finding(refusal, None) is None
    assert claim_refusal_finding(refusal, {}) is None
    assert claim_refusal_finding({**refusal, "head_msg_id": ""}, {"last_msg_id": "msg-7"}) is None
    assert claim_refusal_finding(None, {"last_msg_id": "msg-7"}) is None


def _files(record: Record) -> StateFiles:
    return StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={},
        head_skip={"T-x": record_to_json(record)},
        inflight={},
    )


def test_board_row_names_the_holders_and_the_recovery_only_when_all_are_dead() -> None:
    dead = commit_terminal(
        reason="claim_refused",
        head_msg_id="msg-7",
        record=_launch(None),
        claim_refusal={"verdict": "duplicate", "holders": [{"uuid": A, "class": "local_dead"}]},
    )
    head = {"last_msg_id": "msg-7"}
    got = explain_thread("p", "T-x", head=head, files=_files(dead), scope=SCOPE, now=NOW)
    assert got.causes == ("park_claim_dup_dead",)
    assert A in got.reason and "duplicate" in got.reason
    assert "msg-12948" in got.next_action and "msg-12108" in got.next_action
    alive = commit_terminal(
        reason="claim_refused",
        head_msg_id="msg-7",
        record=_launch(None),
        claim_refusal={"verdict": "duplicate", "holders": [{"uuid": A, "class": "local_alive"}]},
    )
    got = explain_thread("p", "T-x", head=head, files=_files(alive), scope=SCOPE, now=NOW)
    assert got.causes == ("park_claim_dup_alive",)
    assert "行を閉じない" in got.next_action and "msg-12948" not in got.next_action


def test_duplicate_then_a_clean_run_then_a_silent_one_is_not_misread() -> None:
    """Obj-1-12: duplicate → the next launch spawns → that run ends no_progress on the same head.
    The old refusal must not explain the new stop."""
    refused = commit_terminal(
        reason="claim_refused",
        head_msg_id="msg-7",
        record=_launch(None),
        claim_refusal={"verdict": "duplicate", "holders": [{"uuid": A, "class": "local_dead"}]},
    )
    relaunched = _launch(
        commit_observation(now=NOW, head_msg_id="msg-7", token="H", record=refused)
    )
    silent = commit_terminal(reason="no_progress_to_human", head_msg_id="msg-7", record=relaunched)
    got = explain_thread(
        "p", "T-x", head={"last_msg_id": "msg-7"}, files=_files(silent), scope=SCOPE, now=NOW
    )
    assert got.causes == ("park_no_progress",)


def test_an_old_no_progress_park_without_the_field_stays_park_no_progress() -> None:
    files = StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={},
        head_skip={
            "T-x": {"terminal_stop_reason": "no_progress_to_human", "terminal_head_msg_id": "m"}
        },
        inflight={},
    )
    got = explain_thread("p", "T-x", head={"last_msg_id": "m"}, files=files, scope=SCOPE, now=NOW)
    assert got.causes == ("park_no_progress",)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        # A live holder behind a malformed id must still block the all-dead recovery step.
        (f"{A}:local_dead,bad/id:local_alive", "park_claim_dup_alive"),
        (f"bad/id:local_alive,{A}:local_dead", "park_claim_dup_alive"),
        # An unknown class behind a malformed id keeps the check-liveness step.
        (f"{A}:local_dead,bad/id:weird", "park_claim_dup_unknown"),
        (f"{A}:local_dead,bad/id", "park_claim_dup_unknown"),
        # A malformed id with a dead class is still a dead holder.
        (f"{A}:local_dead,bad/id:local_dead", "park_claim_dup_dead"),
    ],
)
def test_malformed_holder_keeps_its_class_in_the_diagnosis(raw: str, code: str) -> None:
    cli = _cli()
    parsed = cli._claim_refusal_from_payload({"claim_verdict": "duplicate", "claim_holders": raw})
    assert parsed is not None
    got = claim_refusal_finding({**parsed, "head_msg_id": "msg-7"}, {"last_msg_id": "msg-7"})
    assert got is not None and got.code == code


def test_claim_wording_is_dated_to_the_refusal() -> None:
    from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK

    for code in ("park_claim_dup_alive", "park_claim_dup_unknown", "park_claim_dup_dead"):
        assert "起動を拒否された時点で" in PLAYBOOK[code].reason
    assert "3 条件をすべて" in PLAYBOOK["park_claim_dup_unknown"].action


#: The wrapper's own capture of the stop line field (deploy/run-conductor-scheduled.ps1,
#: Get-ConductorVerdict): the first non-whitespace run after ``claim_holders=``.
_WRAPPER_CAPTURE = re.compile(r"(^|\s)claim_holders=(\S+)")


@pytest.mark.parametrize(
    ("holders", "classes", "code"),
    [
        # Whitespace in an identifier must not cut the live holder off the token.
        ((A, " bad"), ("local_dead", "local_alive"), "park_claim_dup_alive"),
        ((A, "x y"), ("local_dead", "local_alive"), "park_claim_dup_alive"),
        # Delimiters inside an identifier must not split or merge holders.
        ((A, "b:local_dead"), ("local_dead", "local_alive"), "park_claim_dup_alive"),
        ((A, "b,c"), ("local_dead", "weird"), "park_claim_dup_unknown"),
        ((A, "\tq"), ("local_dead", "local_dead"), "park_claim_dup_dead"),
        # A trailing newline must not slip past the identifier check (``$`` accepts it).
        ((A, "b\n"), ("local_dead", "local_alive"), "park_claim_dup_alive"),
        (("b\n", A), ("local_alive", "local_dead"), "park_claim_dup_alive"),
        # A class carrying a delimiter or whitespace reads unknown.
        ((A, B), ("local_dead", "local_dead x"), "park_claim_dup_unknown"),
    ],
)
def test_holder_survives_the_transport_boundary(
    holders: tuple[str, ...], classes: tuple[str, ...], code: str
) -> None:
    token = _claim_holders_token(_claim(holders, classes))
    assert token is not None
    line = f"conductor stopped: reason=claim_refused claim_holders={token} stop_class=x"
    match = _WRAPPER_CAPTURE.search(line)
    assert match is not None and match.group(2) == token
    parsed = _cli()._claim_refusal_from_payload(
        {"claim_verdict": "duplicate", "claim_holders": match.group(2)}
    )
    assert parsed is not None and len(parsed["holders"]) == len(holders)
    got = claim_refusal_finding({**parsed, "head_msg_id": "msg-7"}, {"last_msg_id": "msg-7"})
    assert got is not None and got.code == code


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ([{"uuid": A, "class": "local_dead"}, None], "park_claim_dup_unknown"),
        ([{"uuid": A, "class": "local_dead"}, "x"], "park_claim_dup_unknown"),
        (
            [{"uuid": A, "class": "local_dead"}, 3, {"uuid": B, "class": "local_alive"}],
            "park_claim_dup_alive",
        ),
        ([None, {"uuid": B, "class": "local_alive"}], "park_claim_dup_alive"),
        (
            [{"uuid": A, "class": "local_dead"}, {"uuid": 7, "class": "local_dead"}],
            "park_claim_dup_dead",
        ),
        (
            [{"uuid": A, "class": "local_dead"}, {"uuid": B, "class": None}],
            "park_claim_dup_unknown",
        ),
    ],
)
def test_malformed_persisted_holder_is_never_lost(raw: list[Any], code: str) -> None:
    refusal = {"verdict": "duplicate", "holders": raw, "head_msg_id": "msg-7"}
    got = claim_refusal_finding(refusal, {"last_msg_id": "msg-7"})
    assert got is not None and got.code == code
