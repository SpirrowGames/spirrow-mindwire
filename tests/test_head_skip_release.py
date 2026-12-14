"""Operator release of a terminal park (T-terminal-stop-clear-keeps-same-head-launch-count).

Design v3.1 (Bohr msg-11801, on v3 msg-11799 and v2 msg-11797; go Einstein msg-11802). An
operator drops a request with ``--mode request-release``; the sweep's own ``decide`` applies it in
its single state write, at most one request per thread per write, with the pre-release record in
the record's ``release_journal`` until ``applied/<request_id>.json`` is written from it.
``commit-launch`` refuses a thread whose journal has no audit file.

Numbering in the test names follows the design's test lists (D6' / D6'' / D6''').
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.head_skip import (
    CLAIM_REFUSED_STOP_REASON,
    Decision,
    Record,
    Verdict,
    commit_launch,
    commit_observation,
    commit_terminal,
    operator_release,
    record_from_json,
    record_to_json,
    release_precondition_failure,
    sanitize_release_reason,
)
from spirrow_mindwire.conductor.stall import STALL_THRESHOLD, is_stalled

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "head_skip_decide.py"


def _load_cli_module() -> Any:
    spec = importlib.util.spec_from_file_location("_head_skip_release_cli_module", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CLI: Any = _load_cli_module()

_T0 = datetime(2026, 12, 10, 3, 0, 0, tzinfo=UTC)
_PROJECT = "spirrow-mindwire"
_TID = "T-a"
_HEAD = "msg-11076"


class _FakeMcp:
    def __init__(self, bodies: dict[str, tuple[str, str]]) -> None:
        self._bodies = bodies

    async def call_tool(self, name: str, params: dict[str, object]) -> object:
        assert name == "chatroom_get_thread"
        got = self._bodies.get(str(params["thread_id"]))
        if got is None:
            return {"messages": []}
        msg_id, body = got
        return {"messages": [{"msg_id": msg_id, "content": body}]}


@pytest.fixture(autouse=True)
def _fake_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeMcp({_TID: (_HEAD, "body\n\nNEXT: Bohr"), "T-b": ("msg-b1", "x\n\nNEXT: Bohr")})
    monkeypatch.setattr(_CLI, "StreamableHttpChatroomMcp", lambda *_a, **_k: fake)


def _parked(count: int = 2, terminal_head: str = _HEAD) -> Record:
    return Record(
        last_launch_at=_T0 - timedelta(hours=1),
        nomination_at_launch="bohr",
        control_at_launch="run",
        head_msg_id_at_launch=_HEAD,
        launch_attempts=2,
        head_observed_at=_T0 - timedelta(hours=1),
        last_observed_head_msg_id=_HEAD,
        last_observed_nomination="bohr",
        terminal_stop_reason="no_progress_to_human",
        terminal_head_msg_id=terminal_head,
        launches_same_head=count,
    )


def _write_state(path: Path, state: dict[str, Record]) -> None:
    path.write_text(json.dumps({k: record_to_json(v) for k, v in state.items()}), encoding="utf-8")


def _read_state(path: Path) -> dict[str, Record]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, Record] = {}
    for k, v in raw.items():
        rec = record_from_json(v)
        assert rec is not None
        out[k] = rec
    return out


def _run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["head_skip_decide.py", *argv])
    return int(_CLI.main())


def _request(
    monkeypatch: pytest.MonkeyPatch,
    state_path: Path,
    *,
    now: datetime = _T0,
    expect: str = _HEAD,
    actor: str = "Fermi",
    reason: str = "duplicate session-board row closed (msg-11728)",
    thread_id: str = _TID,
) -> int:
    payload = {
        "thread_id": thread_id,
        "project": _PROJECT,
        "expect_head_msg_id": expect,
        "actor": actor,
        "reason": reason,
    }
    return _run(
        monkeypatch,
        "--state-file",
        str(state_path),
        "--mode",
        "request-release",
        "--payload",
        json.dumps(payload),
        "--now-iso",
        now.isoformat(),
    )


def _decide(
    monkeypatch: pytest.MonkeyPatch, state_path: Path, *, now: datetime, mode: str = "decide"
) -> int:
    cands = state_path.parent / "cands.json"
    cands.write_text(
        json.dumps([{"thread_id": _TID, "head_msg_id": _HEAD, "control_state": "run"}]),
        encoding="utf-8",
    )
    return _run(
        monkeypatch,
        "--project",
        _PROJECT,
        "--state-file",
        str(state_path),
        "--mode",
        mode,
        "--candidates",
        str(cands),
        "--now-iso",
        now.isoformat(),
    )


def _dir(state_path: Path, sub: str) -> list[dict[str, Any]]:
    d = state_path.parent / "head_skip-release-requests" / sub
    if not d.is_dir():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))]


def _launch(prior: Record | None, head: str, now: datetime) -> Record:
    verdict = Verdict(
        decision=Decision.LAUNCH,
        reason="",
        token="bohr",
        token_raw="Bohr",
        progressed=False,
        attempts_before=0,
        attempts_after=1,
        delay=timedelta(0),
        eligible_at=now,
    )
    return commit_launch(
        now=now, head_msg_id=head, verdict=verdict, control_state="run", prior_record=prior
    )


# --- pure functions ---


def test_commit_terminal_and_observation_never_move_the_count() -> None:
    """D6'-7: outcome and observation carry the count (T42); only a release resets it.

    The one outcome that moves it, ``claim_refused``, takes back exactly one launch step
    (T-session-board-recover-without-claim-store) and never resets it.
    """
    rec = _parked(count=2)
    assert (
        commit_terminal(
            reason=CLAIM_REFUSED_STOP_REASON, head_msg_id=_HEAD, record=rec
        ).launches_same_head
        == 1
    )
    assert commit_terminal(reason="human", head_msg_id=_HEAD, record=rec).launches_same_head == 2
    assert (
        commit_terminal(
            reason="no_progress_to_human", head_msg_id=_HEAD, record=rec
        ).launches_same_head
        == 2
    )
    obs = commit_observation(now=_T0, head_msg_id=_HEAD, token="bohr", record=rec)
    assert obs.launches_same_head == 2
    assert operator_release(record=rec, journal={"request_id": "R"}).launches_same_head == 0


def test_terminal_and_observation_carry_the_journal_and_launch_drops_it() -> None:
    rec = operator_release(record=_parked(), journal={"request_id": "R"})
    assert commit_terminal(reason="human", head_msg_id=_HEAD, record=rec).release_journal == {
        "request_id": "R"
    }
    obs = commit_observation(now=_T0, head_msg_id=_HEAD, token="bohr", record=rec)
    assert obs.release_journal == {"request_id": "R"}
    assert _launch(rec, _HEAD, _T0).release_journal is None


def test_journal_round_trips_and_is_absent_when_unset() -> None:
    plain = _parked()
    assert "release_journal" not in record_to_json(plain)
    released = operator_release(record=plain, journal={"request_id": "R", "actor": "Fermi"})
    back = record_from_json(record_to_json(released))
    assert back is not None and back.release_journal == {"request_id": "R", "actor": "Fermi"}


def test_precondition_matches_launch_head_and_terminal_head() -> None:
    assert release_precondition_failure(None, _HEAD) is not None
    assert release_precondition_failure(_parked(), _HEAD) is None
    assert release_precondition_failure(_parked(), "msg-other") is not None
    # D6'-2: launch head matches, terminal head does not.
    assert release_precondition_failure(_parked(terminal_head="msg-x"), _HEAD) is not None
    # Not parked: accepted (msg-11795 D2).
    unparked = commit_terminal(reason="human", head_msg_id=_HEAD, record=_parked())
    assert release_precondition_failure(unparked, _HEAD) is None


def test_reason_is_one_line_and_capped() -> None:
    assert sanitize_release_reason("a\nb `c`") == "a b 'c'"
    assert len(sanitize_release_reason("x" * 900)) == 500


# --- D6'-4: the count restarts from 0 and reaches the threshold again ---


def test_after_release_the_launch_count_restarts_and_stalls_at_threshold() -> None:
    rec: Record = operator_release(record=_parked(count=2), journal={"request_id": "R"})
    for n in range(1, STALL_THRESHOLD + 1):
        rec = _launch(rec, _HEAD, _T0 + timedelta(minutes=15 * n))
        assert rec.launches_same_head == n
        stalled = is_stalled(launches_same_head=n, launch_head_msg_id=_HEAD, head_msg_id=_HEAD)
        assert stalled is (n >= STALL_THRESHOLD)


# --- request-release / list-releases ---


def test_request_release_writes_only_a_pending_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """D6'-6: the operator entry point never changes head_skip.json's bytes."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    before = state_path.read_bytes()
    assert _request(monkeypatch, state_path, reason="line one\nline `two`") == 0
    assert state_path.read_bytes() == before
    pending = _dir(state_path, "pending")
    assert len(pending) == 1
    assert pending[0]["actor"] == "Fermi"
    assert pending[0]["reason"] == "line one line 'two'"
    assert pending[0]["requested_at"] == _T0.isoformat()
    assert pending[0]["project"] == _PROJECT
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["request"]["request_id"] == pending[0]["request_id"]


@pytest.mark.parametrize("field", ["actor", "reason"])
def test_request_release_refuses_empty_actor_or_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    kwargs: dict[str, Any] = {field: "  "}
    assert _request(monkeypatch, state_path, **kwargs) == 1
    assert _dir(state_path, "pending") == []


def test_request_release_refuses_a_wrong_head_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    assert _request(monkeypatch, state_path, expect="msg-other") == 1
    assert _request(monkeypatch, state_path, thread_id="T-none") == 1
    assert _dir(state_path, "pending") == []


def test_list_releases_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    assert _request(monkeypatch, state_path) == 0
    capsys.readouterr()
    before = state_path.read_bytes()
    assert _run(monkeypatch, "--state-file", str(state_path), "--mode", "list-releases") == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert len(out["pending"]) == 1 and out["applied"] == [] and out["rejected"] == []
    assert state_path.read_bytes() == before


# --- decide applies ---


def test_decide_applies_a_release_and_writes_the_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6'-1: count 0, terminal cleared, applied carries actor / times / reason / prior."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    t1 = _T0 + timedelta(minutes=5)
    assert _decide(monkeypatch, state_path, now=t1) == 0

    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 0
    assert rec.terminal_stop_reason == "" and rec.terminal_head_msg_id == ""
    assert rec.head_msg_id_at_launch == _HEAD and rec.launch_attempts == 2
    applied = _dir(state_path, "applied")
    assert len(applied) == 1
    a = applied[0]
    assert a["actor"] == "Fermi"
    assert a["reason"] == "duplicate session-board row closed (msg-11728)"
    assert a["requested_at"] == _T0.isoformat()
    assert a["applied_at"] == t1.isoformat()
    assert a["prior_record"]["launches_same_head"] == 2
    assert a["prior_record"]["terminal_stop_reason"] == "no_progress_to_human"
    assert _dir(state_path, "pending") == []


def test_decide_rejects_a_request_whose_terminal_head_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6'-2 / D6'-3: judged again at apply time; a mismatch is rejected, state untouched."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    # Between request and apply the park moved to another terminal head.
    _write_state(state_path, {_TID: _parked(count=2, terminal_head="msg-later")})
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.terminal_head_msg_id == "msg-later"
    assert rec.release_journal is None
    rejected = _dir(state_path, "rejected")
    assert len(rejected) == 1 and "terminal_head_msg_id" in rejected[0]["rejection_reason"]
    assert _dir(state_path, "pending") == [] and _dir(state_path, "applied") == []


def test_decide_rejects_a_request_for_a_missing_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    assert _request(monkeypatch, state_path) == 0
    _write_state(state_path, {})
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert len(_dir(state_path, "rejected")) == 1


def test_report_mode_applies_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    assert _request(monkeypatch, state_path) == 0
    before = state_path.read_bytes()
    assert _decide(monkeypatch, state_path, now=_T0, mode="report") == 0
    assert state_path.read_bytes() == before
    assert len(_dir(state_path, "pending")) == 1


def test_a_thread_that_is_not_a_candidate_is_not_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held / quarantined threads are not decide candidates; their request stays pending."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(), "T-b": _parked()})
    rec_b = _parked()
    rec_b.head_msg_id_at_launch = "msg-b1"
    rec_b.terminal_head_msg_id = "msg-b1"
    _write_state(state_path, {_TID: _parked(), "T-b": rec_b})
    assert _request(monkeypatch, state_path, thread_id="T-b", expect="msg-b1") == 0
    assert _decide(monkeypatch, state_path, now=_T0) == 0
    assert _read_state(state_path)["T-b"].launches_same_head == 2
    assert len(_dir(state_path, "pending")) == 1


# --- D6''-5: interruption and recovery ---


def _fail_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("simulated: audit file not written")

    monkeypatch.setattr(_CLI, "_write_applied", boom)


def test_5a_crash_after_save_recovers_from_the_journal_without_reapplying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    t1 = _T0 + timedelta(minutes=5)
    with monkeypatch.context() as m:
        _fail_applied(m)
        # State is saved, the audit file is not: the same disk state a crash there leaves.
        assert _decide(monkeypatch, state_path, now=t1) == 1
    assert _read_state(state_path)[_TID].release_journal is not None
    assert _dir(state_path, "applied") == []

    t2 = _T0 + timedelta(minutes=10)
    assert _decide(monkeypatch, state_path, now=t2) == 0
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 0
    applied = _dir(state_path, "applied")
    assert len(applied) == 1
    assert applied[0]["prior_record"]["launches_same_head"] == 2
    assert applied[0]["prior_record"]["terminal_stop_reason"] == "no_progress_to_human"
    assert applied[0]["applied_at"] == t1.isoformat()
    assert _dir(state_path, "pending") == []


def test_5b_audit_failure_exits_1_and_keeps_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    _fail_applied(monkeypatch)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 1
    assert _read_state(state_path)[_TID].release_journal is not None


def test_5c_pending_not_removed_still_exits_0_and_is_cleaned_next_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_remove_quietly", lambda _p: None)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert len(_dir(state_path, "pending")) == 1
    assert len(_dir(state_path, "applied")) == 1
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert _dir(state_path, "pending") == []
    assert len(_dir(state_path, "applied")) == 1


def test_5d_applied_and_pending_both_present_only_removes_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_remove_quietly", lambda _p: None)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    released = _read_state(state_path)[_TID]
    # The thread launches (dropping the journal) before the next decide sees the stale pending.
    launched = _launch(released, _HEAD, _T0 + timedelta(minutes=6))
    _write_state(state_path, {_TID: launched})
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=20)) == 0
    after = _read_state(state_path)[_TID]
    assert after.launches_same_head == 1  # not released a second time
    assert _dir(state_path, "pending") == []


# --- D6''-8: commit-launch refuses an unaudited release ---


def _commit_launch(monkeypatch: pytest.MonkeyPatch, state_path: Path, now: datetime) -> int:
    payload = {
        "thread_id": _TID,
        "head_msg_id": _HEAD,
        "token": "bohr",
        "token_raw": "Bohr",
        "attempts_after": 1,
        "control_state": "run",
        "head_fetched": True,
    }
    return _run(
        monkeypatch,
        "--state-file",
        str(state_path),
        "--mode",
        "commit-launch",
        "--payload",
        json.dumps(payload),
        "--now-iso",
        now.isoformat(),
    )


def test_commit_launch_refuses_while_the_audit_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    with monkeypatch.context() as m:
        _fail_applied(m)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
    before = state_path.read_bytes()
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=6)) == 1
    assert state_path.read_bytes() == before

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=7)) == 0
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=8)) == 0
    rec = _read_state(state_path)[_TID]
    assert rec.release_journal is None
    assert rec.launches_same_head == 1


# --- D6'''-10: two requests on one thread ---


def _two_requests(monkeypatch: pytest.MonkeyPatch, state_path: Path) -> tuple[str, str]:
    assert _request(monkeypatch, state_path, actor="A", now=_T0) == 0
    assert _request(monkeypatch, state_path, actor="B", now=_T0 + timedelta(seconds=1)) == 0
    by_actor = {p["actor"]: p["request_id"] for p in _dir(state_path, "pending")}
    return by_actor["A"], by_actor["B"]


def test_10a_one_request_per_thread_per_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, rid_b = _two_requests(monkeypatch, state_path)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert [a["request_id"] for a in _dir(state_path, "applied")] == [rid_a]
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [rid_b]


def test_10b_10c_crashes_on_both_requests_keep_each_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, rid_b = _two_requests(monkeypatch, state_path)
    t1, t2, t3 = (_T0 + timedelta(minutes=m) for m in (5, 10, 15))

    real_write = _CLI._write_applied
    calls: list[str] = []

    def fail_for(target: str) -> Any:
        def write(root: Path, journal: dict[str, Any], now: datetime) -> None:
            calls.append(journal["request_id"])
            if journal["request_id"] == target:
                raise OSError("simulated crash before the audit file")
            real_write(root, journal, now)

        return write

    # 10b: decide 1 saves A and stops before A's audit.
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_write_applied", fail_for(rid_a))
        assert _decide(monkeypatch, state_path, now=t1) == 1
    # 10c: decide 2 audits A from its journal, applies B, and stops before B's audit.
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_write_applied", fail_for(rid_b))
        assert _decide(monkeypatch, state_path, now=t2) == 1
    applied = {a["request_id"]: a for a in _dir(state_path, "applied")}
    assert set(applied) == {rid_a}
    assert applied[rid_a]["prior_record"]["launches_same_head"] == 2
    assert applied[rid_a]["applied_at"] == t1.isoformat()
    a_bytes = (
        state_path.parent / "head_skip-release-requests" / "applied" / f"{rid_a}.json"
    ).read_bytes()
    assert _read_state(state_path)[_TID].release_journal["request_id"] == rid_b  # type: ignore[index]

    # decide 3 audits B from its journal; A's audit is untouched.
    assert _decide(monkeypatch, state_path, now=t3) == 0
    applied = {a["request_id"]: a for a in _dir(state_path, "applied")}
    assert set(applied) == {rid_a, rid_b}
    assert applied[rid_b]["applied_at"] == t2.isoformat()
    # B was applied on top of A: its prior is the released record, which is what it replaced.
    assert applied[rid_b]["prior_record"]["launches_same_head"] == 0
    assert applied[rid_b]["prior_record"]["release_journal"]["request_id"] == rid_a
    assert (
        state_path.parent / "head_skip-release-requests" / "applied" / f"{rid_a}.json"
    ).read_bytes() == a_bytes
    assert _dir(state_path, "pending") == []


def test_10d_b_waits_while_a_cannot_be_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, rid_b = _two_requests(monkeypatch, state_path)
    _fail_applied(monkeypatch)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 1
    rec = _read_state(state_path)[_TID]
    assert rec.release_journal is not None and rec.release_journal["request_id"] == rid_a
    assert rid_b in {p["request_id"] for p in _dir(state_path, "pending")}
