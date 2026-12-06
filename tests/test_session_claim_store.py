"""The session-board claim record store (T-session-board-row-orphaned-by-host-crash, v3 D-1)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from spirrow_mindwire.conductor.session_claim_store import (
    CLAIMS_RELATIVE,
    ClaimRecord,
    ClaimStore,
    ClaimStoreRefused,
    default_guard,
)

TOKEN = "f00dfacecafebeef0123456789abcdef"


def _record(uuid: str = "u-1") -> ClaimRecord:
    return ClaimRecord(
        cc_session_uuid=uuid,
        project="p",
        thread_id="T-x",
        identity="Heisenberg",
        mindwire_session_id=TOKEN,
        hostname="host-a",
        conductor_pid=4242,
        conductor_create_time=1.5,
        turn_id="20261206T002139Z-7bc69ee7",
        created_at="2026-12-06T00:00:00Z",
    )


class _OpenGuard:
    """Accepts everything: exercises the store's own logic on any platform."""

    def __init__(self) -> None:
        self.refuse_dir = False
        self.refuse_file = False

    def secure_dir(self, path: Path) -> None:
        if self.refuse_dir:
            raise ClaimStoreRefused(f"{path} grants access beyond its owner")
        path.mkdir(parents=True, exist_ok=True)

    def verify_dir(self, path: Path) -> None:
        if self.refuse_dir:
            raise ClaimStoreRefused("no")

    def verify_file(self, path: Path) -> None:
        if self.refuse_file:
            raise ClaimStoreRefused("no")


def test_round_trip_and_delete(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    store.write(_record())
    assert store.load("u-1") == _record()
    assert [r.cc_session_uuid for r in store.records()] == ["u-1"]
    store.delete("u-1")
    assert store.load("u-1") is None
    store.delete("u-1")  # idempotent


def test_no_temporary_file_is_left(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    store.write(_record())
    assert sorted(p.name for p in (tmp_path / CLAIMS_RELATIVE).iterdir()) == ["u-1.json"]


def test_refused_directory_writes_nothing(tmp_path: Path) -> None:
    guard = _OpenGuard()
    guard.refuse_dir = True
    with pytest.raises(ClaimStoreRefused):
        ClaimStore(tmp_path, guard=guard).write(_record())
    assert not (tmp_path / CLAIMS_RELATIVE / "u-1.json").exists()


def test_refused_final_file_is_removed(tmp_path: Path) -> None:
    guard = _OpenGuard()
    guard.refuse_file = True
    with pytest.raises(ClaimStoreRefused):
        ClaimStore(tmp_path, guard=guard).write(_record())
    assert list((tmp_path / CLAIMS_RELATIVE).iterdir()) == []


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a\\b", "x.json", " u"])
def test_refuses_a_uuid_that_is_not_a_plain_name(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ClaimStoreRefused):
        ClaimStore(tmp_path, guard=_OpenGuard()).write(_record(bad))


def test_token_absent_from_repr_and_errors(tmp_path: Path) -> None:
    assert TOKEN not in repr(_record())
    guard = _OpenGuard()
    guard.refuse_file = True
    with pytest.raises(ClaimStoreRefused) as info:
        ClaimStore(tmp_path, guard=guard).write(_record())
    assert TOKEN not in str(info.value)
    assert TOKEN not in repr(info.value)


def test_unreadable_record_is_skipped_by_records(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    store.write(_record("u-1"))
    (tmp_path / CLAIMS_RELATIVE / "u-2.json").write_text("{not json", encoding="utf-8")
    assert [r.cc_session_uuid for r in store.records()] == ["u-1"]
    with pytest.raises(ClaimStoreRefused):
        store.load("u-2")


def test_record_json_carries_the_token_and_version(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    store.write(_record())
    raw = json.loads((tmp_path / CLAIMS_RELATIVE / "u-1.json").read_text(encoding="utf-8"))
    assert raw["mindwire_session_id"] == TOKEN
    assert raw["version"] == 1


# --- the real guard of this platform -----------------------------------------------------------


def test_real_guard_writes_owner_only(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=default_guard())
    store.write(_record())
    assert store.load("u-1") == _record()
    if sys.platform != "win32":
        assert (tmp_path / CLAIMS_RELATIVE).stat().st_mode & 0o777 == 0o700
        assert (tmp_path / CLAIMS_RELATIVE / "u-1.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_refuses_a_directory_with_foreign_access(tmp_path: Path) -> None:
    store = ClaimStore(tmp_path, guard=default_guard())
    store.write(_record())
    os.chmod(tmp_path / CLAIMS_RELATIVE, 0o755)
    # A write re-secures the directory it created itself; a read verifies and refuses.
    with pytest.raises(ClaimStoreRefused):
        store.load("u-1")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL")
def test_refuses_a_directory_with_foreign_access_windows(tmp_path: Path) -> None:
    import ntsecuritycon
    import win32security

    store = ClaimStore(tmp_path, guard=default_guard())
    store.write(_record())
    path = str(tmp_path / CLAIMS_RELATIVE)
    sd = win32security.GetNamedSecurityInfo(
        path, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
    )
    dacl = sd.GetSecurityDescriptorDacl()
    users = win32security.CreateWellKnownSid(win32security.WinBuiltinUsersSid, None)
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_GENERIC_READ, users)
    win32security.SetNamedSecurityInfo(
        path,
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION,
        None,
        None,
        dacl,
        None,
    )
    with pytest.raises(ClaimStoreRefused):
        store.load("u-1")


@pytest.mark.skipif(not hasattr(os, "symlink") or sys.platform == "win32", reason="symlink")
def test_refuses_a_linked_directory(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (tmp_path / "state" / "session-board").mkdir(parents=True)
    os.symlink(elsewhere, tmp_path / "state" / CLAIMS_RELATIVE)
    with pytest.raises(ClaimStoreRefused):
        ClaimStore(tmp_path / "state", guard=default_guard()).write(_record())
    assert list(elsewhere.iterdir()) == []


def test_process_matches_errs_toward_alive() -> None:
    from spirrow_mindwire.conductor.session_claim_store import (
        current_process_facts,
        process_matches,
        processes_naming,
    )

    me = current_process_facts()
    assert process_matches(me.pid, me.create_time) is True
    assert process_matches(me.pid, None) is True  # no recorded time: counts as the same process
    assert me.create_time is not None
    assert process_matches(me.pid, me.create_time - 3600) is False  # a reused pid
    assert process_matches(0, None) is False
    assert process_matches(2**31 - 2, None) is False
    named = processes_naming("this-text-names-no-process-0f3a9c")
    assert named is not None and os.getpid() not in named
