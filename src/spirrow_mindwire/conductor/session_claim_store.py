"""This host's record of every session-board row it opened (T-session-board-row-orphaned-by-host-
crash-blocks-thread-forever, design v3 msg-10818, go msg-10819).

The board accepts a loop row's ``end`` only with the row's private ``mindwire_session_id``
(Conclair ``plan_declare`` rule 1). :class:`~.session_board.SessionBoard` made that token in memory
and nowhere else, so a conductor that died with a row open left a row nobody could close, and every
later claim for the same thread and identity stopped as ``duplicate``. This module keeps the token
on disk, next to the facts an operator needs to tell whether the row's turn is gone:

* written **before** ``session_declare kind=start`` is sent, so a crash after the start committed
  cannot leave a row without a record (v1 D-1) — and written durably: the file is fsynced, the
  rename is committed (POSIX: fsync of the directory; Windows: ``MOVEFILE_WRITE_THROUGH``), and
  every directory it may have created is flushed into an ancestor that already existed (at
  least through the state dir's parent), before :meth:`ClaimStore.write` returns, so a power loss
  after the start cannot take the record's directory entry, or a new directory above it, with it
  (PR #657 gate rounds 1 and 2). A flush that fails refuses the write, and the start is not sent.
  Pinned by ``tests/test_session_claim_store.py::test_write_commits_the_rename_and_directories``,
  ``::test_new_state_dir_is_committed_into_its_existing_parent`` and
  ``::test_a_failed_flush_refuses_the_write``;
* removed only when the board confirmed the row ended — ``declared``, or ``conflict
  field=ended_at reason=already_set`` after the token check (v3 Obj-2-2);
* written only where only the conductor's own OS account can read it (v2 Obj-1-1): the directory
  carries a protected DACL naming exactly the current user and SYSTEM (POSIX: mode 0700, files
  0600, owned by the euid), and every write first verifies the directory is not a link, is owned
  by us and carries exactly that access. Anything it cannot verify raises
  :class:`ClaimStoreRefused` and the claim is not started (fail closed). Pinned by
  ``tests/test_session_claim_store.py::test_refuses_a_directory_with_foreign_access`` and
  ``::test_refuses_a_linked_directory``.

Whether a host persists at all is decided by the caller: only a host whose turns run as a separate
user (``[turn.isolation] user`` set and this launch's check passed) — otherwise the implementer runs
as the very account the DACL admits, and the record would be readable by the turn (v2 Obj-1-1,
ADR-2026-10-09-23's 2026-11-10 amendment as quoted in msg-10816; I have not read the ADR body).

The token never reaches a log line, a ``repr`` or an exception message (pinned by
``tests/test_session_claim_store.py::test_token_absent_from_repr_and_errors``).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import socket
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

#: ``<state-dir>/session-board/claims/<cc_session_uuid>.json``.
CLAIMS_RELATIVE = Path("session-board") / "claims"
RECORD_VERSION = 1
#: The sweep exports the slot lease's turn id under this name for the conductor it launches.
ENV_SLOT_TURN_ID = "MINDWIRE_SLOT_TURN_ID"

_TMP_PREFIX = ".tmp-"
_SUFFIX = ".json"


class ClaimStoreRefused(Exception):  # noqa: N818 - a refusal, not an error
    """The store could not prove owner-only access, or could not write. Never carries a token."""


@dataclass(frozen=True)
class ClaimRecord:
    """One row this host opened on the board, with what is needed to close it later."""

    cc_session_uuid: str
    project: str
    thread_id: str
    identity: str
    mindwire_session_id: str = field(repr=False)
    hostname: str = ""
    #: The conductor process that claimed the row, and its creation time (seconds since epoch),
    #: so a reused pid is not mistaken for it.
    conductor_pid: int | None = None
    conductor_create_time: float | None = None
    #: Display only (v2 Obj-1-2): never used to decide anything.
    host_boot_time: float | None = None
    #: The slot lease's turn id when the sweep ran this conductor in a slot, else ``None``.
    turn_id: str | None = None
    repo_dir: str | None = None
    created_at: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "version": RECORD_VERSION,
            "cc_session_uuid": self.cc_session_uuid,
            "project": self.project,
            "thread_id": self.thread_id,
            "identity": self.identity,
            "mindwire_session_id": self.mindwire_session_id,
            "hostname": self.hostname,
            "conductor_pid": self.conductor_pid,
            "conductor_create_time": self.conductor_create_time,
            "host_boot_time": self.host_boot_time,
            "turn_id": self.turn_id,
            "repo_dir": self.repo_dir,
            "created_at": self.created_at,
        }

    @classmethod
    def from_json(cls, raw: Any) -> ClaimRecord:
        if not isinstance(raw, dict) or raw.get("version") != RECORD_VERSION:
            raise ValueError("not a claim record of a known version")
        for key in ("cc_session_uuid", "project", "thread_id", "identity", "mindwire_session_id"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise ValueError(f"claim record field {key!r} missing")

        def opt_int(v: Any) -> int | None:
            return v if isinstance(v, int) and not isinstance(v, bool) else None

        def opt_float(v: Any) -> float | None:
            return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None

        def opt_str(v: Any) -> str | None:
            return v if isinstance(v, str) and v else None

        return cls(
            cc_session_uuid=raw["cc_session_uuid"],
            project=raw["project"],
            thread_id=raw["thread_id"],
            identity=raw["identity"],
            mindwire_session_id=raw["mindwire_session_id"],
            hostname=str(raw.get("hostname") or ""),
            conductor_pid=opt_int(raw.get("conductor_pid")),
            conductor_create_time=opt_float(raw.get("conductor_create_time")),
            host_boot_time=opt_float(raw.get("host_boot_time")),
            turn_id=opt_str(raw.get("turn_id")),
            repo_dir=opt_str(raw.get("repo_dir")),
            created_at=str(raw.get("created_at") or ""),
        )


@dataclass(frozen=True)
class ClaimEntry:
    """One file in the claims directory: its record, or why it could not be read."""

    cc_session_uuid: str
    record: ClaimRecord | None
    error: str | None = None


def _sync_dir(path: Path) -> None:
    """Flush ``path``'s own directory entries to disk. Raises ``OSError`` on failure.

    Windows: a directory handle opened with ``GENERIC_WRITE`` and ``FILE_FLAG_BACKUP_SEMANTICS``,
    then ``FlushFileBuffers``. Measured at 2abf554 on 2026-12-06 on the loop host (Windows 11 Pro
    10.0.26200, NTFS, Python 3.13, pywin32): the call succeeds on an existing directory and on
    one just created under the store's protected DACL. The real write path on Windows, through a
    freshly created hierarchy with the real access guard, is pinned by
    ``tests/test_session_claim_store.py::test_windows_real_write_into_a_new_hierarchy`` (runs
    in the local gate on the Windows host; CI is Linux). If the call fails on some host, the
    write is refused and no start is sent (fail closed), never silently undurable.
    """
    if sys.platform == "win32":
        import pywintypes
        import win32con
        import win32file

        try:
            handle = win32file.CreateFile(
                str(path),
                win32con.GENERIC_WRITE,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None,
                win32con.OPEN_EXISTING,
                win32con.FILE_FLAG_BACKUP_SEMANTICS,
                None,
            )
            try:
                win32file.FlushFileBuffers(handle)
            finally:
                handle.Close()
        except pywintypes.error as exc:
            raise OSError(f"could not flush {path}") from exc
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_durably(src: Path, dst: Path) -> None:
    """Rename ``src`` over ``dst`` and return only once the rename is on disk (Windows); POSIX
    commits it through the caller's fsync of the directory. Raises ``OSError`` on failure."""
    if sys.platform == "win32":
        import pywintypes
        import win32file

        try:
            win32file.MoveFileEx(
                str(src),
                str(dst),
                win32file.MOVEFILE_REPLACE_EXISTING | win32file.MOVEFILE_WRITE_THROUGH,
            )
        except pywintypes.error as exc:
            raise OSError("could not rename the claim record") from exc
        return
    os.replace(src, dst)


class AccessGuard(Protocol):
    """Makes and verifies owner-only access. Every method raises :class:`ClaimStoreRefused`."""

    def secure_dir(self, path: Path) -> None: ...

    def verify_dir(self, path: Path) -> None: ...

    def verify_file(self, path: Path) -> None: ...


def _is_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


class PosixAccessGuard:
    """Mode 0700 directory, 0600 files, owned by the effective uid, no symlinks."""

    def secure_dir(self, path: Path) -> None:
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        for part in (path.parent, path):
            if _is_link(part):
                raise ClaimStoreRefused(f"{part} is a link")
            if not part.exists():
                os.mkdir(part, 0o700)
        os.chmod(path, 0o700)
        self.verify_dir(path)

    def _verify(self, path: Path, want_dir: bool) -> None:
        if _is_link(path):
            raise ClaimStoreRefused(f"{path} is a link")
        st = os.lstat(path)
        if want_dir != stat.S_ISDIR(st.st_mode):
            raise ClaimStoreRefused(f"{path} is not a {'directory' if want_dir else 'file'}")
        if st.st_uid != os.geteuid():  # type: ignore[attr-defined,unused-ignore]
            raise ClaimStoreRefused(f"{path} is not owned by this user")
        if st.st_mode & 0o077:
            raise ClaimStoreRefused(f"{path} grants access beyond its owner")

    def verify_dir(self, path: Path) -> None:
        self._verify(path, True)

    def verify_file(self, path: Path) -> None:
        self._verify(path, False)


class WindowsAccessGuard:
    """A protected DACL with exactly the current user and SYSTEM (full control, inherited).

    Files created in the directory inherit it; each one is verified after its rename.
    """

    def __init__(self) -> None:
        import ntsecuritycon
        import win32api
        import win32security

        self._con = ntsecuritycon
        self._sec = win32security
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
        )
        self._me = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        self._system = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)

    def _allowed(self) -> list[Any]:
        return [self._me, self._system]

    def secure_dir(self, path: Path) -> None:
        sec, con = self._sec, self._con
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        for part in (path.parent, path):
            if _is_link(part):
                raise ClaimStoreRefused(f"{part} is a link")
            if not part.exists():
                os.mkdir(part)
        dacl = sec.ACL()
        inherit = sec.OBJECT_INHERIT_ACE | sec.CONTAINER_INHERIT_ACE
        for sid in self._allowed():
            dacl.AddAccessAllowedAceEx(sec.ACL_REVISION, inherit, con.FILE_ALL_ACCESS, sid)
        try:
            sec.SetNamedSecurityInfo(
                str(path),
                sec.SE_FILE_OBJECT,
                # The owner is not set (that needs WRITE_OWNER); it is verified below instead.
                sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                dacl,
                None,
            )
        except Exception as exc:
            raise ClaimStoreRefused(f"could not set owner-only access on {path}") from exc
        self.verify_dir(path)

    def _verify(self, path: Path, want_dir: bool) -> None:
        sec = self._sec
        if _is_link(path):
            raise ClaimStoreRefused(f"{path} is a link")
        if want_dir != path.is_dir():
            raise ClaimStoreRefused(f"{path} is not a {'directory' if want_dir else 'file'}")
        try:
            sd = sec.GetNamedSecurityInfo(
                str(path),
                sec.SE_FILE_OBJECT,
                sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION,
            )
            owner = sd.GetSecurityDescriptorOwner()
            dacl = sd.GetSecurityDescriptorDacl()
            control = sd.GetSecurityDescriptorControl()[0]
        except Exception as exc:
            raise ClaimStoreRefused(f"could not read the access of {path}") from exc
        if owner != self._me:
            raise ClaimStoreRefused(f"{path} is not owned by this user")
        if dacl is None:
            raise ClaimStoreRefused(f"{path} has no DACL (everyone has access)")
        if want_dir and not control & sec.SE_DACL_PROTECTED:
            raise ClaimStoreRefused(f"{path} inherits access from its parent")
        allowed = self._allowed()
        for i in range(dacl.GetAceCount()):
            ace = dacl.GetAce(i)
            (ace_type, _flags), _mask, sid = ace[0], ace[1], ace[2]
            if ace_type != sec.ACCESS_ALLOWED_ACE_TYPE or sid not in allowed:
                raise ClaimStoreRefused(f"{path} grants access beyond this user and SYSTEM")

    def verify_dir(self, path: Path) -> None:
        self._verify(path, True)

    def verify_file(self, path: Path) -> None:
        self._verify(path, False)


def default_guard() -> AccessGuard:
    return WindowsAccessGuard() if sys.platform == "win32" else PosixAccessGuard()


class ClaimStore:
    """The claim records under ``<state_dir>/session-board/claims``."""

    def __init__(
        self,
        state_dir: Path,
        *,
        guard: AccessGuard | None = None,
        sync_dir: Callable[[Path], None] = _sync_dir,
        replace: Callable[[Path, Path], None] = _replace_durably,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._dir = self._state_dir / CLAIMS_RELATIVE
        self._guard_value = guard
        self._sync_dir = sync_dir
        self._replace = replace

    @property
    def directory(self) -> Path:
        return self._dir

    def _guard(self) -> AccessGuard:
        if self._guard_value is None:
            try:
                self._guard_value = default_guard()
            except Exception as exc:
                raise ClaimStoreRefused("owner-only access cannot be checked here") from exc
        return self._guard_value

    def _path(self, cc_uuid: str) -> Path:
        if not cc_uuid or any(c in cc_uuid for c in "/\\:.") or cc_uuid != cc_uuid.strip():
            raise ClaimStoreRefused("not a session uuid")
        return self._dir / f"{cc_uuid}{_SUFFIX}"

    def write(self, record: ClaimRecord) -> None:
        """Write ``record`` atomically under verified owner-only access, or raise.

        The temporary file is created with ``O_CREAT | O_EXCL`` (never an existing name, never
        through a link) in the same directory, fsynced, renamed over the final name, and then
        :meth:`_dirs_to_sync` are flushed — the claims directory (commits the rename) and every
        directory up to and including the first ancestor that existed before this write (commits
        the entry of each directory :meth:`AccessGuard.secure_dir` created, through an ancestor
        that was already there), and never less than up to the state dir's parent. So the record
        and its whole path are on disk before this returns (PR #657 gate round 2 objection 2;
        pinned by ``tests/test_session_claim_store.py::test_new_state_dir_is_committed_into_its_
        existing_parent``).
        """
        guard = self._guard()
        final = self._path(record.cc_session_uuid)
        to_sync = self._dirs_to_sync()
        try:
            guard.secure_dir(self._dir)
        except ClaimStoreRefused:
            raise
        except Exception as exc:
            raise ClaimStoreRefused(f"could not prepare {self._dir}") from exc
        tmp = self._dir / f"{_TMP_PREFIX}{secrets.token_hex(8)}"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        data = json.dumps(record.to_json(), ensure_ascii=False, sort_keys=True).encode()
        try:
            fd = os.open(tmp, flags, 0o600)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            self._replace(tmp, final)
            guard.verify_file(final)
            for directory in to_sync:
                self._sync_dir(directory)
        except ClaimStoreRefused:
            self._discard(tmp)
            self._discard(final)
            raise
        except Exception as exc:
            self._discard(tmp)
            # Not durable means not written: the start must not be sent on its strength.
            self._discard(final)
            # The type only: an OSError's text names paths, never the token, but keep it terse.
            raise ClaimStoreRefused(f"claim record not written ({type(exc).__name__})") from None

    def _dirs_to_sync(self) -> list[Path]:
        """From the claims directory upwards, through the first ancestor that exists now (before
        ``secure_dir`` may create the rest) and at least through the state dir's parent."""
        claims = Path(os.path.abspath(self._dir))
        chain = [claims, *claims.parents]
        state_parent = Path(os.path.abspath(self._state_dir)).parent
        last = chain.index(state_parent) if state_parent in chain else len(chain) - 1
        for i, directory in enumerate(chain):
            if directory.exists():
                last = max(last, i)
                break
        return chain[: last + 1]

    def load(self, cc_uuid: str) -> ClaimRecord | None:
        """The record for ``cc_uuid``, ``None`` when there is none. Raises when it is unreadable."""
        path = self._path(cc_uuid)
        if not path.exists():
            return None
        return self._read(path)

    def _read(self, path: Path) -> ClaimRecord:
        guard = self._guard()
        guard.verify_dir(self._dir)
        guard.verify_file(path)
        try:
            return ClaimRecord.from_json(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:
            raise ClaimStoreRefused(f"{path.name} is not a readable claim record") from exc

    def verify(self) -> None:
        """Raise unless the claims directory is absent or carries verified owner-only access."""
        if not self._dir.exists() and not _is_link(self._dir):
            return
        self._guard().verify_dir(self._dir)

    def entries(self) -> list[ClaimEntry]:
        """Every record file, readable or not: an unreadable one is an entry with ``record=None``
        and the reason, never skipped (PR #657 gate round 1 objection 3). Pinned by
        ``tests/test_session_claim_store.py::test_unreadable_record_is_an_entry_with_its_reason``.
        """
        if not self._dir.is_dir():
            return []
        out: list[ClaimEntry] = []
        for path in sorted(self._dir.glob(f"*{_SUFFIX}")):
            if path.name.startswith(_TMP_PREFIX):
                continue
            uuid = path.name[: -len(_SUFFIX)]
            try:
                out.append(ClaimEntry(uuid, self._read(path)))
            except ClaimStoreRefused as exc:
                out.append(ClaimEntry(uuid, None, str(exc)))
        return out

    def records(self) -> list[ClaimRecord]:
        """The readable records only. A caller that acts on "all of a turn's rows" must use
        :meth:`entries`, which reports the unreadable ones too."""
        return [e.record for e in self.entries() if e.record is not None]

    def delete(self, cc_uuid: str) -> None:
        self._path(cc_uuid).unlink(missing_ok=True)

    @staticmethod
    def _discard(path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


# --- the facts a record carries about the process that wrote it -------------------------------


@dataclass(frozen=True)
class ProcessFacts:
    hostname: str
    pid: int
    create_time: float | None
    boot_time: float | None


def current_process_facts() -> ProcessFacts:
    import psutil

    create: float | None
    boot: float | None
    try:
        create = float(psutil.Process(os.getpid()).create_time())
    except Exception:
        create = None
    try:
        boot = float(psutil.boot_time())
    except Exception:
        boot = None
    return ProcessFacts(socket.gethostname(), os.getpid(), create, boot)


#: A recorded creation time and a live process's may differ by float rounding only.
CREATE_TIME_TOLERANCE_S = 1.0


def process_matches(pid: int, create_time: float | None) -> bool:
    """Whether ``pid`` is alive AND is the process recorded (same creation time).

    Errs toward "alive": a process that cannot be inspected, or a record without a creation
    time, counts as the recorded one. Pinned by
    ``tests/test_session_claim_store.py::test_process_matches_errs_toward_alive``.
    """
    import psutil

    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if create_time is None:
            return True
        return abs(float(proc.create_time()) - create_time) <= CREATE_TIME_TOLERANCE_S
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return True


def _self_and_ancestors() -> set[int] | None:
    """This process and every process above it; ``None`` when the chain cannot be read."""
    import psutil

    try:
        proc = psutil.Process(os.getpid())
        return {proc.pid, *(p.pid for p in proc.parents())}
    except Exception:
        return None


def processes_naming(text: str) -> list[int] | None:
    """The pids whose command line contains ``text``; ``None`` when they cannot be listed.

    The implementer's CLI runs with ``--session-id <cc_session_uuid>`` (claude_agent_sdk
    ``subprocess_cli.py``), so a live turn process names its row's uuid. The caller itself and
    its ancestors are left out: ``mindwire session-board-recover --uuid <uuid>`` names the uuid in
    its own command line, and on Windows so does the ``mindwire.exe`` launcher above it (and any
    shell that ran it) — none of them is the turn (PR #657 gate round 1 objection 1; pinned by
    ``tests/test_session_claim_store.py::test_processes_naming_skips_itself_but_finds_another``).
    A process whose command line cannot be read is skipped; a failure to enumerate at all, or to
    read our own ancestry, is ``None``.
    """
    import psutil

    mine = _self_and_ancestors()
    if mine is None:
        return None
    found: list[int] = []
    try:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            pid = int(proc.info["pid"])
            if pid in mine:
                continue
            cmdline = proc.info.get("cmdline") or []
            if any(text in str(part) for part in cmdline):
                found.append(pid)
    except Exception:
        return None
    return found


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


RecordFactory = Callable[[str, str, str, str, str], ClaimRecord]


__all__ = [
    "CLAIMS_RELATIVE",
    "ENV_SLOT_TURN_ID",
    "AccessGuard",
    "ClaimEntry",
    "ClaimRecord",
    "ClaimStore",
    "ClaimStoreRefused",
    "PosixAccessGuard",
    "ProcessFacts",
    "RecordFactory",
    "WindowsAccessGuard",
    "current_process_facts",
    "default_guard",
    "process_matches",
    "processes_naming",
    "utc_now_iso",
]
