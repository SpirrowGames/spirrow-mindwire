"""Operator release of a terminal park (T-terminal-stop-clear-keeps-same-head-launch-count).

Design v3.1 (Bohr msg-11801, on v3 msg-11799 and v2 msg-11797; go Einstein msg-11802). An
operator drops a request with ``--mode request-release``; the sweep's own ``decide`` applies it in
its single state write, at most one request per thread per write, with the pre-release record in
the record's ``release_journal`` until ``applied/<request_id>.json`` is written from it.
``commit-launch`` refuses a thread whose journal has no audit file.

Numbering in the test names follows the design's test lists (D6' / D6'' / D6''').
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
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


#: The module's own value, read at import (follow-up to #701, Bohr msg-12322 Obj-6-3). No fixture
#: patches it: every test runs on the production value unless it opts out itself.
_RELEASES_SHIPPED_AS_IMPORTED: Any = _CLI.RELEASES_SHIPPED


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
    # The previous release is linked by id, not nested (gate #701 r1 #8).
    assert "release_journal" not in applied[rid_b]["prior_record"]
    assert applied[rid_b]["prior_release_request_id"] == rid_a
    assert applied[rid_a]["prior_release_request_id"] is None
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


# --- gate #701 round 1 (Bohr msg-12245) ---------------------------------------------------------


def _release_root(state_path: Path) -> Path:
    return state_path.parent / "head_skip-release-requests"


def _decide_with(
    monkeypatch: pytest.MonkeyPatch, state_path: Path, cands: list[dict[str, Any]], now: datetime
) -> int:
    path = state_path.parent / "cands.json"
    path.write_text(json.dumps(cands), encoding="utf-8")
    return _run(
        monkeypatch,
        "--project",
        _PROJECT,
        "--state-file",
        str(state_path),
        "--mode",
        "decide",
        "--candidates",
        str(path),
        "--now-iso",
        now.isoformat(),
    )


# A: one thread is released once per write, however often it is a candidate.


def test_a_duplicate_candidates_apply_one_request_and_audit_nothing_before_the_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, rid_b = _two_requests(monkeypatch, state_path)
    applied_at_save: list[int] = []
    real_save = _CLI._save_state

    def save(path: Path, state: dict[str, Record]) -> None:
        applied_at_save.append(len(_dir(state_path, "applied")))
        real_save(path, state)

    monkeypatch.setattr(_CLI, "_save_state", save)
    cand = {"thread_id": _TID, "head_msg_id": _HEAD, "control_state": "run"}
    assert (
        _decide_with(monkeypatch, state_path, [cand, dict(cand)], _T0 + timedelta(minutes=5)) == 0
    )
    assert applied_at_save == [0]
    assert [a["request_id"] for a in _dir(state_path, "applied")] == [rid_a]
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [rid_b]
    assert _read_state(state_path)[_TID].release_journal["request_id"] == rid_a  # type: ignore[index]


def test_a_apply_releases_dedups_thread_ids_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, _rid_b = _two_requests(monkeypatch, state_path)
    new_state, applied_now = _CLI._apply_releases(
        project=_PROJECT,
        thread_ids=[_TID, _TID],
        state=_read_state(state_path),
        root=_release_root(state_path),
        now=_T0 + timedelta(minutes=5),
    )
    assert applied_now == [_TID]
    assert new_state[_TID].release_journal["request_id"] == rid_a
    assert _dir(state_path, "applied") == []  # written only after the state write
    assert len(_dir(state_path, "pending")) == 2


# B: reading and accepting request files.


def test_b_an_unreadable_request_stays_pending_and_state_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    real_bytes, real_text = Path.read_bytes, Path.read_text

    def denied(self: Path) -> bool:
        return "pending" in self.parts

    def read_bytes(self: Path) -> bytes:
        if denied(self):
            raise PermissionError(13, "simulated sharing violation", str(self))
        return real_bytes(self)

    def read_text(self: Path, *a: Any, **k: Any) -> str:
        if denied(self):
            raise PermissionError(13, "simulated sharing violation", str(self))
        return real_text(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", read_bytes)
        m.setattr(Path, "read_text", read_text)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None
    assert rec.terminal_stop_reason == "no_progress_to_human"
    assert len(_dir(state_path, "pending")) == 1
    assert _dir(state_path, "rejected") == [] and _dir(state_path, "applied") == []
    # Readable again: the next tick applies it.
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert _read_state(state_path)[_TID].launches_same_head == 0


def test_b_invalid_utf8_is_rejected_with_raw_and_a_good_request_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    bad = _release_root(state_path) / "pending" / "BADUTF8.json"
    bad.write_bytes(b'{"thread_id": "T-a", "actor": "\xff"}')
    capsys.readouterr()
    assert _run(monkeypatch, "--state-file", str(state_path), "--mode", "list-releases") == 0
    listed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert {"file": "BADUTF8.json"}.items() <= next(
        e for e in listed["pending"] if e.get("file") == "BADUTF8.json"
    ).items()
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rejected = _dir(state_path, "rejected")
    assert len(rejected) == 1
    assert rejected[0]["request_id"] == "BADUTF8"
    assert "UTF-8" in rejected[0]["rejection_reason"] and rejected[0]["rejected_at"]
    assert "\\xff" in rejected[0]["raw"]
    assert len(_dir(state_path, "applied")) == 1
    assert _read_state(state_path)[_TID].launches_same_head == 0
    assert _run(monkeypatch, "--state-file", str(state_path), "--mode", "list-releases") == 0


def test_b_list_releases_reports_unreadable_and_malformed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    root = _release_root(state_path)
    for sub in ("pending", "applied", "rejected"):
        (root / sub).mkdir(parents=True)
        (root / sub / "broken.json").write_text("{", encoding="utf-8")
        (root / sub / "list.json").write_text("[]", encoding="utf-8")
        (root / sub / "dir.json").mkdir()
    capsys.readouterr()
    assert _run(monkeypatch, "--state-file", str(state_path), "--mode", "list-releases") == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    for sub in ("pending", "applied", "rejected"):
        by_file = {e["file"]: e for e in out[sub]}
        assert "malformed" in by_file["broken.json"]
        assert "malformed" in by_file["list.json"]
        assert by_file["dir.json"]["unreadable"] is True and by_file["dir.json"]["error"]


def _valid_request_body(rid: str) -> dict[str, Any]:
    return {
        "request_id": rid,
        "requested_at": _T0.isoformat(),
        "thread_id": _TID,
        "project": _PROJECT,
        "expect_head_msg_id": _HEAD,
        "actor": "Fermi",
        "reason": "duplicate session-board row closed",
    }


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("no actor", lambda b: b.pop("actor")),
        ("empty reason", lambda b: b.update(reason="  ")),
        ("actor not a str", lambda b: b.update(actor=123)),
        ("reason not normalized", lambda b: b.update(reason="line one\nline `two`")),
        ("request_id is not the file name", lambda b: b.update(request_id="OTHERID")),
    ],
)
def test_b_an_incomplete_request_is_rejected_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, mutate: Any
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    body = _valid_request_body("REQ1")
    mutate(body)
    pending = _release_root(state_path) / "pending"
    pending.mkdir(parents=True)
    (pending / "REQ1.json").write_text(json.dumps(body), encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None, label
    assert rec.terminal_stop_reason == "no_progress_to_human"
    rejected = _dir(state_path, "rejected")
    assert len(rejected) == 1 and rejected[0]["request_id"] == "REQ1"
    assert rejected[0]["rejection_reason"] and rejected[0]["rejected_at"]
    assert _dir(state_path, "applied") == [] and _dir(state_path, "pending") == []


def test_b_the_unmutated_request_body_is_valid() -> None:
    assert _CLI.validate_release_request(_valid_request_body("REQ1"), "REQ1") is None


# C: an audit is a file that matches the journal, not a path that exists.


def _plant(path: Path, kind: str) -> None:
    if kind == "empty":
        path.write_bytes(b"")
    elif kind == "broken":
        path.write_text('{"request_id": ', encoding="utf-8")
    elif kind == "directory":
        path.mkdir()
    else:  # "other": a well-formed object for the same id with different content
        path.write_text(
            json.dumps({"request_id": path.stem, "actor": "someone else", "applied_at": "x"}),
            encoding="utf-8",
        )


@pytest.mark.parametrize("kind", ["empty", "broken", "directory", "other"])
def test_c_a_bad_audit_file_does_not_count_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    t1 = _T0 + timedelta(minutes=5)
    with monkeypatch.context() as m:
        _fail_applied(m)
        assert _decide(monkeypatch, state_path, now=t1) == 1
    rid = _read_state(state_path)[_TID].release_journal["request_id"]  # type: ignore[index]
    applied_dir = _release_root(state_path) / "applied"
    applied_dir.mkdir(parents=True, exist_ok=True)
    _plant(applied_dir / f"{rid}.json", kind)

    before = state_path.read_bytes()
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=6)) == 1
    assert state_path.read_bytes() == before
    assert _read_state(state_path)[_TID].release_journal is not None

    rc = _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=7))
    if kind == "directory":
        # The journal cannot be written over a directory: exit 1, journal kept, still refused.
        assert rc == 1
        assert _read_state(state_path)[_TID].release_journal is not None
        assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=8)) == 1
        assert (_release_root(state_path) / "pending" / f"{rid}.json").exists()
    else:
        # Rewritten from the journal: the first applied_at and prior_record survive.
        assert rc == 0
        audit = json.loads((applied_dir / f"{rid}.json").read_text(encoding="utf-8"))
        assert audit["applied_at"] == t1.isoformat() and audit["actor"] == "Fermi"
        assert audit["prior_record"]["launches_same_head"] == 2
        assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=8)) == 0
        assert _read_state(state_path)[_TID].release_journal is None


@pytest.mark.parametrize("sub", ["applied", "rejected"])
@pytest.mark.parametrize("kind", ["empty", "broken", "directory", "other"])
def test_c_a_pending_request_is_kept_when_its_outcome_file_does_not_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, sub: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    rid = _dir(state_path, "pending")[0]["request_id"]
    out_dir = _release_root(state_path) / sub
    out_dir.mkdir(parents=True)
    _plant(out_dir / f"{rid}.json", kind)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [rid]
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None


# D: the decide help no longer promises that decide leaves the launch family alone.


def test_d_decide_help_states_the_release_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        _run(monkeypatch, "--help")
    text = " ".join(capsys.readouterr().out.split())
    assert "refresh observation only" not in text
    assert "operator release" in text and "launches_same_head" in text


# --- gate #701 round 2 (Bohr msg-12249) ---------------------------------------------------------

# G: a pending request is dropped only for a complete recorded disposition.

_ISO = (_T0 + timedelta(minutes=1)).isoformat()


def _pending_request(monkeypatch: pytest.MonkeyPatch, state_path: Path) -> dict[str, Any]:
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    return req


def _complete_outcome(req: dict[str, Any], sub: str) -> dict[str, Any]:
    if sub == "applied":
        return {
            **req,
            "applied_at": _ISO,
            "audit_written_at": _ISO,
            "prior_record": record_to_json(_parked(count=2)),
            "prior_release_request_id": None,
        }
    return {**req, "rejected_at": _ISO, "rejection_reason": "expect_head_msg_id moved"}


#: Spelled out (not read from the module) so the cases also collect against an older script.
_KEYS = [
    "request_id",
    "thread_id",
    "project",
    "actor",
    "reason",
    "requested_at",
    "expect_head_msg_id",
]
_G_CASES = (
    [("applied", k, how) for k in _KEYS for how in ("missing", "wrong")]
    + [
        ("applied", k, how)
        for k in ("applied_at", "audit_written_at")
        for how in ("missing", "wrong")
    ]
    + [("applied", "prior_record", how) for how in ("missing", "wrong")]
    + [("rejected", k, how) for k in _KEYS for how in ("missing", "wrong")]
    + [("rejected", "rejected_at", how) for how in ("missing", "wrong")]
    + [("rejected", "rejection_reason", how) for how in ("missing", "wrong")]
)
_WRONG: dict[str, Any] = {
    "applied_at": "not a time",
    "audit_written_at": "not a time",
    "rejected_at": "not a time",
    "prior_record": "not an object",
    "rejection_reason": "   ",
}


@pytest.mark.parametrize(("sub", "field", "how"), _G_CASES)
def test_g_an_incomplete_outcome_keeps_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sub: str, field: str, how: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    outcome = _complete_outcome(req, sub)
    if how == "missing":
        outcome.pop(field)
    else:
        outcome[field] = _WRONG.get(field, f"WRONG-{field}")
    out_dir = _release_root(state_path) / sub
    out_dir.mkdir(parents=True)
    (out_dir / f"{req['request_id']}.json").write_text(json.dumps(outcome), encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [req["request_id"]]
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None


@pytest.mark.parametrize("sub", ["applied", "rejected"])
def test_g_a_conflicting_actor_keeps_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sub: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    outcome = {**_complete_outcome(req, sub), "actor": "someone else"}
    out_dir = _release_root(state_path) / sub
    out_dir.mkdir(parents=True)
    (out_dir / f"{req['request_id']}.json").write_text(json.dumps(outcome), encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [req["request_id"]]
    assert _read_state(state_path)[_TID].launches_same_head == 2


def test_g_a_raw_only_rejection_with_the_same_id_keeps_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    out_dir = _release_root(state_path) / "rejected"
    out_dir.mkdir(parents=True)
    body = {
        "request_id": req["request_id"],
        "raw": "{",
        "rejected_at": _ISO,
        "rejection_reason": "not JSON",
    }
    (out_dir / f"{req['request_id']}.json").write_text(json.dumps(body), encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [req["request_id"]]


def test_g_positive_control_a_real_rejection_settles_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on both heads: what ``_reject(request=req)`` writes is a complete disposition."""
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    pending = _release_root(state_path) / "pending" / f"{req['request_id']}.json"
    body = pending.read_bytes()
    _CLI._reject(
        _release_root(state_path),
        pending,
        "operator test",
        _T0,
        request=req,
        request_sha256=hashlib.sha256(body).hexdigest(),
        conflicted=frozenset(),
    )
    assert not pending.exists()
    pending.write_bytes(body)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _dir(state_path, "pending") == []
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None


def test_g_positive_control_a_real_audit_settles_the_pending_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on both heads: what ``_write_applied(journal)`` writes is a complete disposition."""
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    body = (_release_root(state_path) / "pending" / f"{req['request_id']}.json").read_bytes()
    journal = {
        **{k: req[k] for k in _KEYS},
        "request_sha256": hashlib.sha256(body).hexdigest(),
        "applied_at": _ISO,
        "prior_record": record_to_json(_parked(count=2)),
        "prior_release_request_id": None,
    }
    _CLI._write_applied(_release_root(state_path), journal, _T0 + timedelta(minutes=2))
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _dir(state_path, "pending") == []
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2 and rec.release_journal is None  # not applied again


# F: no exception from one request file stops decide or list-releases.

_DEEP = "[" * 100000 + "]" * 100000
_BIG_INT = '{"x": ' + "9" * 5000 + "}"
_F_CASES = [pytest.param(_DEEP, id="nesting-100000"), pytest.param(_BIG_INT, id="int-5000-digits")]


@pytest.fixture
def _pinned_int_digit_limit() -> Any:
    """``_BIG_INT`` is undecodable only under a digit limit below 5000. The limit is configurable
    (``PYTHONINTMAXSTRDIGITS``, 0 = off), so pin CPython's default for each test and restore the
    caller's afterwards (gate #701 r3 advisory 4). Used only by the tests that decode
    ``_BIG_INT`` (gate #705 r1 advisory 6)."""
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(before)


@pytest.mark.usefixtures("_pinned_int_digit_limit")
@pytest.mark.parametrize("content", _F_CASES)
def test_f_a_decoder_limit_file_is_rejected_and_a_neighbour_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (_release_root(state_path) / "pending" / "BAD.json").write_text(content, encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rejected = _dir(state_path, "rejected")
    assert [r["request_id"] for r in rejected] == ["BAD"]
    assert rejected[0]["raw"] and rejected[0]["rejection_reason"] and rejected[0]["rejected_at"]
    assert len(_dir(state_path, "applied")) == 1
    assert _dir(state_path, "pending") == []
    assert _read_state(state_path)[_TID].launches_same_head == 0


@pytest.mark.usefixtures("_pinned_int_digit_limit")
def test_f_list_releases_lists_decoder_limit_files_as_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked()})
    pending = _release_root(state_path) / "pending"
    pending.mkdir(parents=True)
    (pending / "DEEP.json").write_text(_DEEP, encoding="utf-8")
    (pending / "BIGINT.json").write_text(_BIG_INT, encoding="utf-8")
    capsys.readouterr()
    assert _run(monkeypatch, "--state-file", str(state_path), "--mode", "list-releases") == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    by_file = {e["file"]: e for e in out["pending"]}
    assert "malformed" in by_file["DEEP.json"] and "malformed" in by_file["BIGINT.json"]


@pytest.mark.usefixtures("_pinned_int_digit_limit")
@pytest.mark.parametrize("content", _F_CASES)
def test_f_a_decoder_limit_audit_is_rewritten_from_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    t1 = _T0 + timedelta(minutes=5)
    with monkeypatch.context() as m:
        _fail_applied(m)
        assert _decide(monkeypatch, state_path, now=t1) == 1
    rid = _read_state(state_path)[_TID].release_journal["request_id"]  # type: ignore[index]
    applied_dir = _release_root(state_path) / "applied"
    applied_dir.mkdir(parents=True, exist_ok=True)
    (applied_dir / f"{rid}.json").write_text(content, encoding="utf-8")
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=6)) == 1
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=7)) == 0
    audit = json.loads((applied_dir / f"{rid}.json").read_text(encoding="utf-8"))
    assert audit["applied_at"] == t1.isoformat()
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=8)) == 0
    assert _read_state(state_path)[_TID].release_journal is None


def _two_threads_with_a_bad_stem(
    monkeypatch: pytest.MonkeyPatch, state_path: Path
) -> tuple[str, str]:
    rec_b = _parked(count=2)
    rec_b.head_msg_id_at_launch = "msg-b1"
    rec_b.terminal_head_msg_id = "msg-b1"
    _write_state(state_path, {_TID: _parked(count=2), "T-b": rec_b})
    assert _request(monkeypatch, state_path) == 0
    assert _request(monkeypatch, state_path, thread_id="T-b", expect="msg-b1") == 0
    by_tid = {p["thread_id"]: p["request_id"] for p in _dir(state_path, "pending")}
    return by_tid[_TID], by_tid["T-b"]


def _decide_two(monkeypatch: pytest.MonkeyPatch, state_path: Path) -> int:
    cands = [
        {"thread_id": _TID, "head_msg_id": _HEAD, "control_state": "run"},
        {"thread_id": "T-b", "head_msg_id": "msg-b1", "control_state": "run"},
    ]
    return _decide_with(monkeypatch, state_path, cands, _T0 + timedelta(minutes=5))


@pytest.mark.parametrize("target", ["validate_release_request", "_outcome_settles"])
def test_f_a_raising_judgement_leaves_that_file_pending_and_the_neighbour_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    bad_rid, good_rid = _two_threads_with_a_bad_stem(monkeypatch, state_path)
    real = getattr(_CLI, target)

    def boom(*args: Any, **kwargs: Any) -> Any:
        # validate_release_request(req, stem) and _outcome_settles(root, rid, req): the id is arg 1.
        if args[1] == bad_rid:
            raise RuntimeError("simulated bug")
        return real(*args, **kwargs)

    monkeypatch.setattr(_CLI, target, boom)
    assert _decide_two(monkeypatch, state_path) == 0
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [bad_rid]
    assert [a["request_id"] for a in _dir(state_path, "applied")] == [good_rid]
    state = _read_state(state_path)
    assert state[_TID].launches_same_head == 2 and state[_TID].release_journal is None
    assert state["T-b"].launches_same_head == 0


# --- the RELEASES_SHIPPED switch (gate #701 r3 msg-12256; follow-up msg-12322 Obj-6-3) ----------


def _releases_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit opt-in to the switched-off configuration; the module itself ships with ``True``."""
    monkeypatch.setattr(_CLI, "RELEASES_SHIPPED", False)


def _tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_off_i_the_module_ships_with_release_turned_on() -> None:
    assert _RELEASES_SHIPPED_AS_IMPORTED is True
    assert _CLI.RELEASES_SHIPPED is True


def test_on_request_release_and_decide_work_with_the_real_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: no monkeypatch of the switch anywhere on this path."""
    assert _CLI.RELEASES_SHIPPED is True
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=1)) == 0
    assert _dir(state_path, "pending") == []
    (applied,) = _dir(state_path, "applied")
    assert applied["request_id"] == req["request_id"]
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 0 and rec.terminal_stop_reason == ""


def test_off_ii_request_release_exits_2_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _releases_off(monkeypatch)
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    state_before = state_path.read_bytes()
    assert _request(monkeypatch, state_path) == 2
    assert "not available in this release" in capsys.readouterr().err
    assert not _release_root(state_path).exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["head_skip.json"]
    assert state_path.read_bytes() == state_before


def test_off_iii_decide_applies_nothing_and_touches_no_release_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    root = _release_root(state_path)
    before = _tree(root)
    assert list(before) == [str(Path("pending") / f"{req['request_id']}.json")]
    _releases_off(monkeypatch)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=1)) == 0
    assert _tree(root) == before
    assert not (root / "applied").exists() and not (root / "rejected").exists()
    rec = _read_state(state_path)[_TID]
    assert rec.launches_same_head == 2
    assert rec.terminal_stop_reason == "no_progress_to_human"
    assert rec.release_journal is None


# --- gate #701 round 3 (Bohr msg-12254): INV-R1 / INV-R2 / INV-R3 -------------------------------


def _pending_file(state_path: Path, rid: str) -> Path:
    return _release_root(state_path) / "pending" / f"{rid}.json"


def _rewrite_pending(path: Path, mutation: str) -> None:
    body = json.loads(path.read_text(encoding="utf-8"))
    if mutation == "actor-B":
        body["actor"] = "B"
    else:  # "extra-field": every disposition key equal, the bytes differ
        body["note"] = "added after the request was judged"
    path.write_text(json.dumps(body), encoding="utf-8")


# R1: a pending file is removed only while its bytes are the ones its outcome records.


@pytest.mark.parametrize("mutation", ["actor-B", "extra-field"])
@pytest.mark.parametrize("audit", ["audit-missing", "audit-present"])
def test_r1_recovery_does_not_remove_a_pending_file_rewritten_after_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit: str, mutation: str
) -> None:
    """The gate's sequence (r3 #1): journal in state, the pending file then rewritten."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    rid = req["request_id"]
    with monkeypatch.context() as m:
        if audit == "audit-missing":
            _fail_applied(m)
            m.setattr(_CLI, "_remove_quietly", lambda _p: None)
            assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
        else:
            m.setattr(_CLI, "_remove_quietly", lambda _p: None)
            assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _read_state(state_path)[_TID].release_journal is not None
    pending = _pending_file(state_path, rid)
    _rewrite_pending(pending, mutation)
    rewritten = pending.read_bytes()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert pending.read_bytes() == rewritten
    (applied,) = _dir(state_path, "applied")
    assert applied["actor"] == "Fermi" and "note" not in applied
    assert _dir(state_path, "rejected") == []


def test_r1_a_pending_file_changed_after_its_rejection_is_written_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    pending = _pending_file(state_path, req["request_id"])
    # The park moved: the request is rejected at apply time (precondition).
    _write_state(state_path, {_TID: _parked(count=2, terminal_head="msg-later")})
    real = _CLI._write_json_atomic

    def write_then_touch(path: Path, obj: dict[str, Any]) -> None:
        real(path, obj)
        if path.parent.name == "rejected":
            _rewrite_pending(pending, "extra-field")

    monkeypatch.setattr(_CLI, "_write_json_atomic", write_then_touch)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert len(_dir(state_path, "rejected")) == 1
    assert pending.exists() and "note" in json.loads(pending.read_text(encoding="utf-8"))


def test_r1_a_pending_file_changed_after_its_audit_is_written_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    pending = _pending_file(state_path, req["request_id"])
    real = _CLI._write_applied

    def write_then_touch(root: Path, journal: dict[str, Any], now: datetime) -> None:
        real(root, journal, now)
        _rewrite_pending(pending, "actor-B")

    monkeypatch.setattr(_CLI, "_write_applied", write_then_touch)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    (applied,) = _dir(state_path, "applied")
    assert applied["actor"] == "Fermi"
    assert pending.exists() and json.loads(pending.read_text(encoding="utf-8"))["actor"] == "B"


# R2: one outcome per id, never written over (except the journal's own audit rewrite).


def test_r2_a_malformed_pending_file_with_an_applied_id_is_not_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    rid = req["request_id"]
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    applied_path = _release_root(state_path) / "applied" / f"{rid}.json"
    applied_bytes = applied_path.read_bytes()
    pending = _pending_file(state_path, rid)
    pending.write_text("{", encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert not (_release_root(state_path) / "rejected" / f"{rid}.json").exists()
    assert applied_path.read_bytes() == applied_bytes
    assert pending.read_text(encoding="utf-8") == "{"


def test_r2_an_existing_rejection_is_not_written_over_by_a_new_pending_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    pending = _pending_file(state_path, "X")
    pending.parent.mkdir(parents=True)
    pending.write_text("not json", encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rejected_path = _release_root(state_path) / "rejected" / "X.json"
    rejected_bytes = rejected_path.read_bytes()
    assert not pending.exists()
    pending.write_text("still not json", encoding="utf-8")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert rejected_path.read_bytes() == rejected_bytes
    assert pending.read_text(encoding="utf-8") == "still not json"


_R2_REJECTED_KINDS = {
    "malformed": "{",
    "reason-not-normalized": json.dumps(
        {**_valid_request_body("REQ1"), "reason": "line one\nline `two`"}
    ),
    "actor-not-a-str": json.dumps({**_valid_request_body("REQ1"), "actor": 123}),
}


@pytest.mark.parametrize("kind", list(_R2_REJECTED_KINDS))
def test_r2_positive_control_a_rejection_left_pending_is_settled_without_rejecting_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    pending = _pending_file(state_path, "REQ1")
    pending.parent.mkdir(parents=True)
    pending.write_text(_R2_REJECTED_KINDS[kind], encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_remove_quietly", lambda _p: None)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    rejected_path = _release_root(state_path) / "rejected" / "REQ1.json"
    rejected_bytes = rejected_path.read_bytes()
    assert pending.exists()
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert not pending.exists()
    assert rejected_path.read_bytes() == rejected_bytes


# R3: while a pending file cannot be identified, no new release is applied.


def _unreadable_for(monkeypatch: pytest.MonkeyPatch, stems: set[str], how: str) -> None:
    real = _CLI._read_request_file

    def read(path: Path) -> Any:
        if path.stem in stems and path.parent.name == "pending":
            if how == "raises":
                raise RuntimeError("simulated reader bug")
            return _CLI._RequestFile(path, _CLI._REQ_UNREADABLE, why="simulated lock")
        return real(path)

    monkeypatch.setattr(_CLI, "_read_request_file", read)


@pytest.mark.parametrize("how", ["raises", "unreadable"])
def test_r3_an_unidentified_earlier_request_keeps_a_later_one_from_jumping_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    rid_a, rid_b = _two_requests(monkeypatch, state_path)
    with monkeypatch.context() as m:
        _unreadable_for(m, {rid_a}, how)
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _dir(state_path, "applied") == []
    assert sorted(p["request_id"] for p in _dir(state_path, "pending")) == sorted([rid_a, rid_b])
    assert _read_state(state_path)[_TID].launches_same_head == 2
    # Readable again: the earlier request goes first.
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert [a["request_id"] for a in _dir(state_path, "applied")] == [rid_a]
    assert [p["request_id"] for p in _dir(state_path, "pending")] == [rid_b]


def test_r3_an_unreadable_file_for_another_thread_blocks_every_new_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    rid_a, rid_b = _two_threads_with_a_bad_stem(monkeypatch, state_path)
    _unreadable_for(monkeypatch, {rid_b}, "unreadable")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _dir(state_path, "applied") == []
    assert {p["request_id"] for p in _dir(state_path, "pending")} == {rid_a, rid_b}
    assert _read_state(state_path)[_TID].launches_same_head == 2


def test_r3_positive_control_recovery_still_runs_while_a_file_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    t1 = _T0 + timedelta(minutes=5)
    with monkeypatch.context() as m:
        _fail_applied(m)
        assert _decide(monkeypatch, state_path, now=t1) == 1
    rid = _read_state(state_path)[_TID].release_journal["request_id"]  # type: ignore[index]
    _pending_file(state_path, "LOCKED").write_text("{}", encoding="utf-8")
    _unreadable_for(monkeypatch, {"LOCKED"}, "unreadable")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    audit = json.loads(
        (_release_root(state_path) / "applied" / f"{rid}.json").read_text(encoding="utf-8")
    )
    assert audit["applied_at"] == t1.isoformat()


# --- INV-R2a (Bohr msg-12322 / msg-12324): a journal next to a rejection is not reconciled ------


def _journal_with_pending(
    monkeypatch: pytest.MonkeyPatch, state_path: Path, *, audit: str
) -> tuple[str, Path]:
    """A release saved in state whose pending file is still there; its audit missing or present."""
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    rid = req["request_id"]
    with monkeypatch.context() as m:
        m.setattr(_CLI, "_remove_quietly", lambda _p: None)
        if audit == "missing":
            _fail_applied(m)
            assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
        else:
            assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 0
    assert _read_state(state_path)[_TID].release_journal is not None
    return rid, _pending_file(state_path, rid)


def _matching_rejection(state_path: Path, rid: str, pending: Path) -> Path:
    """A complete rejection of the pending bytes, as ``_reject(request=...)`` would write it."""
    req = json.loads(pending.read_text(encoding="utf-8"))
    body = {
        **_complete_outcome(req, "rejected"),
        "request_sha256": hashlib.sha256(pending.read_bytes()).hexdigest(),
    }
    path = _release_root(state_path) / "rejected" / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_r2a_journal_and_rejection_without_audit_keep_everything_and_refuse_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    rejected = _matching_rejection(state_path, rid, pending)
    pending_before, rejected_before = pending.read_bytes(), rejected.read_bytes()
    capsys.readouterr()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert f"release {rid}: journal and rejection both present" in capsys.readouterr().err
    assert pending.read_bytes() == pending_before
    assert rejected.read_bytes() == rejected_before
    assert not (_release_root(state_path) / "applied" / f"{rid}.json").exists()
    assert _read_state(state_path)[_TID].release_journal is not None
    before = state_path.read_bytes()
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=11)) == 1
    assert state_path.read_bytes() == before


def test_r2a_journal_and_rejection_with_an_incomplete_audit_keep_everything_and_refuse_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    applied = _release_root(state_path) / "applied" / f"{rid}.json"
    applied.parent.mkdir(parents=True, exist_ok=True)
    applied.write_text("{}", encoding="utf-8")
    rejected = _matching_rejection(state_path, rid, pending)
    pending_before, rejected_before = pending.read_bytes(), rejected.read_bytes()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert pending.read_bytes() == pending_before
    assert rejected.read_bytes() == rejected_before
    assert applied.read_text(encoding="utf-8") == "{}"
    assert _read_state(state_path)[_TID].release_journal is not None
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=11)) == 1


def test_r2a_journal_and_rejection_with_a_complete_audit_keep_everything_and_allow_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="present")
    applied = _release_root(state_path) / "applied" / f"{rid}.json"
    applied_before = applied.read_bytes()
    rejected = _matching_rejection(state_path, rid, pending)
    pending_before, rejected_before = pending.read_bytes(), rejected.read_bytes()
    capsys.readouterr()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert f"release {rid}: journal and rejection both present" in capsys.readouterr().err
    assert pending.read_bytes() == pending_before
    assert rejected.read_bytes() == rejected_before
    assert applied.read_bytes() == applied_before
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=11)) == 0


def test_r2a_settle_pending_refuses_a_conflicted_stem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second check at the deletion point: a caller that skipped the intake guard still
    cannot remove a conflicted pending file, even with a complete matching outcome."""
    state_path = tmp_path / "head_skip.json"
    req = _pending_request(monkeypatch, state_path)
    pending = _pending_file(state_path, req["request_id"])
    _matching_rejection(state_path, req["request_id"], pending)
    root = _release_root(state_path)
    assert not _CLI._settle_pending(root, pending, conflicted={req["request_id"]})
    assert pending.exists()
    assert _CLI._settle_pending(root, pending, conflicted=frozenset())
    assert not pending.exists()


# --- gate #705 round 1: the sweep itself never puts a rejection next to a journal ---------------


@pytest.mark.parametrize("content", ["{not json", "invalid"])
def test_r2a_journal_pending_malformed_is_not_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    """r1 #1: journal saved, audit missing, its pending file then malformed or invalid. Intake
    must not reject it before step 1 writes the audit: one outcome, the applied one."""
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    if content == "invalid":
        body = json.loads(pending.read_text(encoding="utf-8"))
        body["actor"] = ""
        pending.write_text(json.dumps(body), encoding="utf-8")
    else:
        pending.write_text(content, encoding="utf-8")
    pending_before = pending.read_bytes()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    root = _release_root(state_path)
    assert not (root / "rejected" / f"{rid}.json").exists()
    assert (root / "applied" / f"{rid}.json").exists()
    assert pending.read_bytes() == pending_before  # not its bytes: left for the operator
    assert _read_state(state_path)[_TID].release_journal is not None
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=11)) == 0


def test_r2a_journal_pending_untouched_is_settled_by_step_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reserved id is still settled in the recovery tick, against the audit step 1 wrote."""
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert (_release_root(state_path) / "applied" / f"{rid}.json").exists()
    assert not pending.exists()
    assert _dir(state_path, "rejected") == []


def test_r2a_rejection_before_finish_writes_no_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """r1 #2: a rejection that appears after the state write and before the audit."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    (req,) = _dir(state_path, "pending")
    rid = req["request_id"]
    pending = _pending_file(state_path, rid)
    real_finish = _CLI._finish_releases
    made: list[Path] = []
    rejected_bytes: list[bytes] = []

    def reject_then_finish(**kwargs: Any) -> list[str]:
        made.append(_matching_rejection(state_path, rid, pending))
        rejected_bytes.append(made[0].read_bytes())  # the baseline, before finish runs
        return list(real_finish(**kwargs))

    monkeypatch.setattr(_CLI, "_finish_releases", reject_then_finish)
    pending_before = pending.read_bytes()
    capsys.readouterr()
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=5)) == 1
    assert len(made) == 1
    (rejected_before,) = rejected_bytes
    assert f"release {rid}: journal and rejection both present" in capsys.readouterr().err
    assert not (_release_root(state_path) / "applied" / f"{rid}.json").exists()
    assert pending.read_bytes() == pending_before
    assert made[0].read_bytes() == rejected_before
    assert _read_state(state_path)[_TID].release_journal is not None
    assert _commit_launch(monkeypatch, state_path, _T0 + timedelta(minutes=6)) == 1


def test_r2a_reserved_pending_is_not_settled_against_a_foreign_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r2 #1: journal for actor A, audit missing; the pending file rewritten to actor B and a
    complete applied/ for B's bytes put next to it. Intake must not settle B against that foreign
    audit; step 1 rewrites the audit from A's journal, and B's bytes stay for the operator."""
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    _rewrite_pending(pending, "actor-B")
    req_b = json.loads(pending.read_text(encoding="utf-8"))
    foreign = {
        **_complete_outcome(req_b, "applied"),
        "request_sha256": hashlib.sha256(pending.read_bytes()).hexdigest(),
    }
    applied = _release_root(state_path) / "applied" / f"{rid}.json"
    applied.parent.mkdir(parents=True, exist_ok=True)
    applied.write_text(json.dumps(foreign), encoding="utf-8")
    pending_before = pending.read_bytes()

    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert pending.exists() and pending.read_bytes() == pending_before
    audit = json.loads(applied.read_text(encoding="utf-8"))
    assert audit["actor"] == "Fermi"  # rewritten from A's journal, not B's foreign audit
    assert _dir(state_path, "rejected") == []


def test_r2a_reserved_first_read_fails_not_settled_on_foreign_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r3 #1: as the r2 #1 case, but intake's first read of the pending file fails (a passing
    lock) and the reread inside settlement succeeds. The unreadable branch must not settle a
    reserved id against the foreign audit; step 1 rewrites A's audit and B's bytes stay."""
    state_path = tmp_path / "head_skip.json"
    rid, pending = _journal_with_pending(monkeypatch, state_path, audit="missing")
    _rewrite_pending(pending, "actor-B")
    req_b = json.loads(pending.read_text(encoding="utf-8"))
    foreign = {
        **_complete_outcome(req_b, "applied"),
        "request_sha256": hashlib.sha256(pending.read_bytes()).hexdigest(),
    }
    applied = _release_root(state_path) / "applied" / f"{rid}.json"
    applied.parent.mkdir(parents=True, exist_ok=True)
    applied.write_text(json.dumps(foreign), encoding="utf-8")
    pending_before = pending.read_bytes()

    real = _CLI._read_request_file
    failed: list[Path] = []

    def first_read_fails(path: Path) -> Any:
        if path.stem == rid and path.parent.name == "pending" and not failed:
            failed.append(path)
            return _CLI._RequestFile(path, _CLI._REQ_UNREADABLE, why="simulated passing lock")
        return real(path)

    monkeypatch.setattr(_CLI, "_read_request_file", first_read_fails)
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=10)) == 0
    assert failed  # the unreadable branch was taken
    assert pending.exists() and pending.read_bytes() == pending_before
    audit = json.loads(applied.read_text(encoding="utf-8"))
    assert audit["actor"] == "Fermi"  # rewritten from A's journal, not B's foreign audit
    assert _dir(state_path, "rejected") == []


def test_r3_an_unreadable_conflicted_file_still_blocks_other_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r1 #3: INV-R3 holds for an unreadable pending file even when its id is conflicted."""
    state_path = tmp_path / "head_skip.json"
    rid_a, pending_a = _journal_with_pending(monkeypatch, state_path, audit="missing")
    state = _read_state(state_path)
    rec_b = _parked(count=2)
    rec_b.head_msg_id_at_launch = "msg-b1"
    rec_b.terminal_head_msg_id = "msg-b1"
    state["T-b"] = rec_b
    _write_state(state_path, state)
    assert _request(monkeypatch, state_path, thread_id="T-b", expect="msg-b1") == 0
    _matching_rejection(state_path, rid_a, pending_a)
    _unreadable_for(monkeypatch, {rid_a}, "unreadable")
    pending_before = pending_a.read_bytes()

    assert _decide_two(monkeypatch, state_path) == 0
    assert _dir(state_path, "applied") == []
    assert _read_state(state_path)["T-b"].launches_same_head == 2
    assert _read_state(state_path)["T-b"].release_journal is None
    assert pending_a.read_bytes() == pending_before


# --- INV-W (Bohr msg-12324 / msg-12326): ids made by request-release, published without replace --


def _request_payload(state_path: Path, **extra: Any) -> list[str]:
    payload = {
        "thread_id": _TID,
        "project": _PROJECT,
        "expect_head_msg_id": _HEAD,
        "actor": "Fermi",
        "reason": "duplicate session-board row closed (msg-11728)",
        **extra,
    }
    return [
        "--state-file",
        str(state_path),
        "--mode",
        "request-release",
        "--payload",
        json.dumps(payload),
        "--now-iso",
        _T0.isoformat(),
    ]


def test_w_a_caller_supplied_request_id_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    argv = _request_payload(state_path, request_id="caller-chosen")
    assert _run(monkeypatch, *argv) == 2
    assert "carries request_id" in capsys.readouterr().err
    assert not _release_root(state_path).exists()


def test_w_two_identical_submissions_get_two_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    assert _request(monkeypatch, state_path) == 0
    assert _request(monkeypatch, state_path) == 0
    rids = [p["request_id"] for p in _dir(state_path, "pending")]
    assert len(rids) == 2 and rids[0] != rids[1]
    assert all(len(r) == 32 and int(r, 16) >= 0 for r in rids)


@pytest.mark.parametrize("sub", ["pending", "applied", "rejected"])
def test_w_a_generated_id_already_present_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sub: str
) -> None:
    """The public interface cannot republish an occupied name, even if the generator repeats."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    taken = _release_root(state_path) / sub / "deadbeef.json"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b'{"occupied": true}')
    root_before = _tree(_release_root(state_path))
    monkeypatch.setattr(_CLI, "_new_request_id", lambda: "deadbeef")
    assert _request(monkeypatch, state_path) == 2
    assert _tree(_release_root(state_path)) == root_before


def test_w_a_request_is_invisible_to_decide_until_it_is_linked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    real_link = os.link
    linked: list[str] = []

    def decide_then_link(src: Any, dst: Any) -> None:
        linked.append(Path(dst).name)
        assert Path(src).name.endswith(".tmp") and Path(src).exists()
        assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=1)) == 0
        assert _dir(state_path, "applied") == [] and _dir(state_path, "rejected") == []
        real_link(src, dst)

    with monkeypatch.context() as m:
        m.setattr(_CLI.os, "link", decide_then_link)
        assert _request(monkeypatch, state_path) == 0
    assert len(linked) == 1  # published through the link, not by a replace
    assert _read_state(state_path)[_TID].launches_same_head == 2
    assert len(_dir(state_path, "pending")) == 1
    assert _decide(monkeypatch, state_path, now=_T0 + timedelta(minutes=2)) == 0
    assert len(_dir(state_path, "applied")) == 1
    assert _read_state(state_path)[_TID].launches_same_head == 0


def test_w_temp_removed_before_link_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    real_link = os.link

    def cleanup_then_link(src: Any, dst: Any) -> None:
        Path(src).unlink()
        real_link(src, dst)

    with monkeypatch.context() as m:
        m.setattr(_CLI.os, "link", cleanup_then_link)
        assert _request(monkeypatch, state_path) == 2
    captured = capsys.readouterr()
    assert "request not published" in captured.err
    assert captured.out == ""
    pending_dir = _release_root(state_path) / "pending"
    assert list(pending_dir.iterdir()) == []


def test_w_existing_temp_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """r1 #4: a temp file this call did not create survives its failed publication."""
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    tmp = _release_root(state_path) / "pending" / ".deadbeef.tmp"
    tmp.parent.mkdir(parents=True)
    tmp.write_bytes(b"another publisher's payload")
    monkeypatch.setattr(_CLI, "_new_request_id", lambda: "deadbeef")
    assert _request(monkeypatch, state_path) == 2
    assert "request not published" in capsys.readouterr().err
    assert tmp.read_bytes() == b"another publisher's payload"
    assert not _pending_file(state_path, "deadbeef").exists()


def _tmp_unlink_patched(monkeypatch: pytest.MonkeyPatch, exc: type[OSError]) -> list[str]:
    real_unlink = Path.unlink
    hits: list[str] = []

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".tmp"):
            hits.append(self.name)
            if exc is FileNotFoundError:
                real_unlink(self)  # an operator's live cleanup got there first
            raise exc(f"simulated {exc.__name__}")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    return hits


def test_w_temp_removed_after_link_still_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    capsys.readouterr()
    with monkeypatch.context() as m:
        hits = _tmp_unlink_patched(m, FileNotFoundError)
        assert _request(monkeypatch, state_path) == 0
    captured = capsys.readouterr()
    rid = json.loads(captured.out)["request"]["request_id"]
    assert hits == [f".{rid}.tmp"]  # the post-link cleanup ran and found its file gone
    published = json.loads(_pending_file(state_path, rid).read_text(encoding="utf-8"))
    assert published["request_id"] == rid and published["actor"] == "Fermi"
    assert len([ln for ln in captured.err.splitlines() if ln.strip()]) <= 1
    assert list((_release_root(state_path) / "pending").glob("*.tmp")) == []


def test_w_permission_error_after_link_still_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "head_skip.json"
    _write_state(state_path, {_TID: _parked(count=2)})
    capsys.readouterr()
    with monkeypatch.context() as m:
        _tmp_unlink_patched(m, PermissionError)
        assert _request(monkeypatch, state_path) == 0
    captured = capsys.readouterr()
    rid = json.loads(captured.out)["request"]["request_id"]
    assert _pending_file(state_path, rid).exists()
    assert "was not removed" in captured.err
    left = list((_release_root(state_path) / "pending").glob(".*.tmp"))
    assert [p.name for p in left] == [f".{rid}.tmp"]
