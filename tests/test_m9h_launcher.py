"""M-9h E0: the job launcher on its own (thread T-agent-context-redaction-and-post-chokepoint,
msg-12283 / 12285 / 12287 / 12289, go msg-12290). The E0 cases need Windows and the .NET
Framework ``csc``; elsewhere they are skipped. The record-refusal tests run everywhere."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "m9h_launcher_harness", ROOT / "scripts" / "m9h_launcher_harness.py"
)
assert _spec and _spec.loader
h: Any = importlib.util.module_from_spec(_spec)
sys.modules["m9h_launcher_harness"] = h
_spec.loader.exec_module(h)

needs_launcher = pytest.mark.skipif(
    h.find_csc() is None, reason="needs Windows and the .NET Framework csc"
)


@pytest.fixture(scope="module")
def exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return Path(h.build_launcher(tmp_path_factory.mktemp("m9h-build")))


# ---------------------------------------------------------------------- record refusal (everywhere)


def _write(trial: Any, name: str, body: str) -> None:
    (trial.dir / name).write_text(body, encoding="utf-8", newline="\n")


def test_record_of_another_trial_is_refused(tmp_path: Path) -> None:
    t = h.Trial(tmp_path)
    _write(t, f"record-{t.nonce}.json", json.dumps({"nonce": "0" * 32, "launcher_pid": 1}))
    assert t.read_record(0.2) is None


def test_half_written_record_is_refused(tmp_path: Path) -> None:
    t = h.Trial(tmp_path)
    _write(t, f"record-{t.nonce}.json", '{"nonce": "' + t.nonce + '", "launcher_')
    assert t.read_record(0.2) is None


def test_temp_record_is_never_read(tmp_path: Path) -> None:
    t = h.Trial(tmp_path)
    _write(t, f"record-{t.nonce}.json.tmp", json.dumps({"nonce": t.nonce}))
    assert t.read_record(0.2) is None


def test_stale_record_from_an_earlier_trial_is_not_seen(tmp_path: Path) -> None:
    old = h.Trial(tmp_path)
    _write(old, f"record-{old.nonce}.json", json.dumps({"nonce": old.nonce}))
    new = h.Trial(tmp_path)
    assert new.dir != old.dir and new.nonce != old.nonce
    assert new.read_record(0.2) is None


def test_ack_is_placed_by_rename_with_the_nonce_only(tmp_path: Path) -> None:
    t = h.Trial(tmp_path)
    t.place_ack()
    assert t.files() == [f"ack-{t.nonce}"]
    assert (t.dir / f"ack-{t.nonce}").read_text(encoding="utf-8") == t.nonce


# ---------------------------------------------------------------------- E0 (Windows + csc)


@needs_launcher
def test_e0_normal(exe: Path, tmp_path: Path) -> None:
    r = h.case_normal(exe, tmp_path)
    assert r["accepted"] and r["roundtrip"] and r["eof"]
    assert r["exit_code"] == 3
    assert r["job_before_spawn"]


@needs_launcher
def test_e0_spawn_fail(exe: Path, tmp_path: Path) -> None:
    r = h.case_spawn_fail(exe, tmp_path)
    assert r["exit_code"] == h.EXIT_SPAWN
    assert r["eof"]
    assert r["files_left"] == []  # no record, no temp file


@needs_launcher
def test_e0_cli_crash(exe: Path, tmp_path: Path) -> None:
    r = h.case_crash(exe, tmp_path)
    assert r["job_before_spawn"] and r["accepted"] and r["eof"]
    assert r["exit_code"] == 7
    assert r["job_active_after"] == 0


@needs_launcher
def test_e0_stdin_close(exe: Path, tmp_path: Path) -> None:
    r = h.case_stdin_close(exe, tmp_path)
    assert r["accepted"] and r["roundtrip_before_close"]
    assert r["cli_exited_on_eof"] and r["cli_exit_code"] == 0
    assert r["eof"] and r["exit_code"] == 0
    assert r["job_active_after"] == 0


@needs_launcher
def test_e0_launcher_killed_reclaims_cli_and_child(exe: Path, tmp_path: Path) -> None:
    r = h.case_launcher_killed(exe, tmp_path)
    assert r["alive_before"]
    assert not r["job_handle_held_by_harness"]
    assert r["cli_ended"] and r["child_ended"]


@needs_launcher
def test_e0_ack_never_explicit_stop(exe: Path, tmp_path: Path) -> None:
    r = h.case_ack_never(exe, tmp_path)
    assert r["alive_before"]
    assert r["launcher_exit_code"] == h.EXIT_EXPIRED
    assert r["cli_ended"] and r["child_ended"]
    assert not r["accepted_written"]


@needs_launcher
def test_e0_ack_never_job_query_empties_the_job(exe: Path, tmp_path: Path) -> None:
    r = h.case_ack_never_job_query(exe, tmp_path)
    assert r["launcher_exit_code"] == h.EXIT_EXPIRED
    assert r["job_active_after"] == 0
    assert r["cli_ended"] and r["child_ended"]


@needs_launcher
def test_e0_terminate_failure_falls_back_to_kill_on_close(exe: Path, tmp_path: Path) -> None:
    r = h.case_terminate_fails(exe, tmp_path)
    assert r["alive_before"]
    assert r["launcher_exit_code"] == h.EXIT_TERMINATE_FAILED
    assert r["cli_ended"] and r["child_ended"]
    assert not r["accepted_written"]


@needs_launcher
def test_e0_decision_loop_on_injected_clock(exe: Path, tmp_path: Path) -> None:
    r = h.case_selftest(exe, tmp_path)
    assert r["rc"] == 0
    # Obj-34-1: accepted only with the ack present AND the clock read after the look < deadline
    assert r["ack_present_t_before_deadline"] == {"outcome": "Accept", "t": "9999", "looks": "1"}
    assert r["ack_present_t_equals_deadline"]["outcome"] == "Expire"
    # msg-12288 order: ack placed after the deadline, before the next look
    late = r["ack_after_deadline_before_next_look"]
    assert late == {
        "outcome": "Expire",
        "t": "10020",
        "looks": "2",
    }
    # expiry decided first: the later ack is never looked at
    assert r["expiry_decided_then_ack_placed"] == {"outcome": "Expire", "t": "10000", "looks": "1"}
    assert r["ack_first_t_before_deadline"] == {"outcome": "Accept", "t": "9600", "looks": "2"}
