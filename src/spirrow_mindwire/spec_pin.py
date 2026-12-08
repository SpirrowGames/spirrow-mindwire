"""`.mindwire/pin` writer — SPEC-2026-09-20-pin-hardening-and-id-audit I-3.

The dispatcher (the T13 :class:`~spirrow_mindwire.dispatcher.core.Dispatcher`; the Phase 0/1
watcher dispatcher that also called it has been removed)
writes ``.mindwire/pin`` into the working tree BEFORE every implementer /
naysayer dispatch (SPEC-2026-09-20 §2.1 D-32, §3-B, §3-C).

Design in one paragraph. Absent-pin means "the dispatcher did not do its job"
under the SPEC-2026-09-20 body of ``OBL-SPEC-PIN``; every dispatch must
therefore carry a pin. A pin is written in one of two shapes: **resolved**
(§3-A, when the dispatcher knows the SPEC-id for the thread) or
**bootstrap** (§3-B, when it does not — the sanctioned proceed-on-body
code). Which shape is written is decided by the mapping table
(:class:`SpecPinMapping`, loaded from ``spec/process/spec_pin_map.yaml``,
keyed by (project, thread) — T-dispatcher-thread-spec-pin-mapping design
D-1..D-4): if the thread is mapped and the entry resolves on the clone
(:func:`resolve_entry`), write resolved; if the thread is unmapped, write
bootstrap; if the thread IS mapped but the entry does not resolve, that
is an operational fault — the dispatcher raises :class:`PinDispatchAbortError`
rather than silently degrading to bootstrap (Bohr msg-3991 objection 3:
"mapping fault を bootstrap の annunciator で埋葬してしまう" is fail-open
and forbidden).

The canonical bootstrap pin values follow §3-C verbatim:

  ``schema_version: 1``
  ``mode: bootstrap``
  ``pinned_at: <ISO-8601 UTC "Z">``
  ``pinned_by: dispatcher``
  ``reason: "..."``

`pinned_by: dispatcher` is the canonical bootstrap value per §3-C; a
non-code role identifier is not applied here because the entity writing
the pin is the dispatcher (msg-3991 rejection of Einstein Objection 1:
the identity role registry names loop-role authors, and `pinned_by` is
the pin-file-writer identity — a different domain).

The 7 resolved-form fields (``spec_id`` / ``thread`` / ``repo`` /
``branch`` / ``path`` / ``blob_sha`` / ``commit``) are explicitly NOT
present on a bootstrap pin (§3-A: mixing any of them fires
``PROHIBITED_FIELD`` on the reader side). The writer does not set
``mode: resolved`` explicitly in a resolved-form pin either — §3-A
declares it as ``optional (default: resolved)``, and omitting it
minimises byte-drift with pre-SPEC-2026-09-20 pins that never had a
``mode`` field.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import yaml

from .value_objects import Role

logger = logging.getLogger(__name__)

_PIN_RELATIVE_PATH = Path(".mindwire") / "pin"

# Roles whose dispatch requires a `.mindwire/pin` write per SPEC-2026-09-20
# §2.1 D-32. The proposer runs in the same repo, but the spec's target of
# the OBL-SPEC-PIN body is the implementer / naysayer face (see role fields
# in spec/process/obligations.yaml); D-32 speaks only to "implementer /
# naysayer dispatch". Widening this set is a spec change, not an
# implementation choice — new roles that need a pin get added when a
# successor spec says so.
_PIN_REQUIRED_ROLES: frozenset[Role] = frozenset({Role.IMPLEMENTER, Role.NAYSAYER})

# The canonical dispatcher identity written into `pinned_by` for bootstrap
# pins (SPEC-2026-09-20 §3-C canonical example). See module docstring for
# why this value is `dispatcher` rather than one of the 7 registry roles.
DISPATCHER_PINNED_BY: str = "dispatcher"


class SpecPinError(Exception):
    """Base class for spec-pin writer errors."""


class PinDispatchAbortError(SpecPinError):
    """The dispatch cannot proceed because a resolved pin cannot be constructed.

    Raised when the mapping table names a spec for the thread
    (:meth:`SpecPinMapping.entry_for` returned an entry) but the writer
    cannot build a resolved pin from it — the clone is detached, its origin
    is not the entry's repo, ``origin/main`` cannot be fetched, the path is
    not a blob on ``origin/main``, or the blob's front-matter ``spec_id`` is
    not the entry's. Bohr msg-3991 objection 3: silently degrading to
    bootstrap in any of these cases is fail-open — it buries a mapping fault
    under the annunciator that ``ABSENT`` / ``BOOTSTRAP`` was designed to
    expose. Instead, the dispatcher aborts loudly so the operator can see the
    fault (the spec_id and path the mapping named, and the concrete cause).

    The ``cause`` string is copied verbatim into the exception message; it MUST
    read as a full sentence that names the actual cause of the abort, because
    it is the only free-text explanation an operator sees (measured PR-review
    #335 finding: a fixed "is unreadable" prefix contradicted the actual
    cause). The ``check`` CLI prints the same ``cause`` on a failed check.
    """

    def __init__(
        self, *, spec_id: str, path: str, cause: str, thread_id: str, project: str = ""
    ) -> None:
        self.spec_id = spec_id
        self.path = path
        self.cause = cause
        self.thread_id = thread_id
        self.project = project
        where = f"{project}/{thread_id}" if project else thread_id
        super().__init__(
            f"cannot write resolved `.mindwire/pin` for thread {where!r}: "
            f"mapping names spec_id={spec_id!r} at path {path!r} but {cause}. "
            "Refusing to degrade to bootstrap (mapping fault must not be buried "
            "under the BOOTSTRAP annunciator — SPEC-2026-09-20 §3-B, Bohr msg-3991)."
        )


class SpecPinMapError(SpecPinError):
    """The thread → spec mapping file is missing, malformed or inconsistent.

    Raised by :func:`load_mapping`; the composition root turns it into
    ``SystemExit`` so the daemon refuses to start (design D-1, fail-closed).
    """


@dataclass(frozen=True)
class SpecPinEntry:
    """One row of ``spec/process/spec_pin_map.yaml`` (design D-1).

    ``(project, thread)`` is the key. ``repo`` is the expected basename of the
    clone's ``origin`` (``.git`` stripped); ``path`` is the spec file's path
    inside that repo, read at ``origin/main``. There is deliberately no
    ``commit``: the pin uses ``origin/main``'s tip at dispatch time (design
    D-3 / Obj-1-4), so an update of the same path on main is picked up by the
    next dispatch.
    """

    project: str
    thread: str
    spec_id: str
    repo: str
    path: str


class SpecPinMapping(Protocol):
    """(project, thread) → :class:`SpecPinEntry` table consulted by :class:`SpecPinWriter`.

    Bohr msg-3991 disposition of Objection 3 draws the line:

    - no entry (this method returns ``None``) → bootstrap
    - entry + resolvable on the clone → resolved
    - entry + not resolvable → :class:`PinDispatchAbortError`
    """

    def entry_for(self, project: str, thread_id: str) -> SpecPinEntry | None: ...


class _EmptyMapping:
    """A mapping with no entries — every thread returns ``None`` (bootstrap).

    Satisfies :class:`SpecPinMapping` structurally. The production mapping is
    loaded from ``spec/process/spec_pin_map.yaml`` by :func:`load_mapping`.
    """

    def entry_for(self, project: str, thread_id: str) -> SpecPinEntry | None:
        del project, thread_id
        return None


EMPTY_MAPPING: SpecPinMapping = _EmptyMapping()


@dataclass(frozen=True)
class TableMapping:
    """The :class:`SpecPinMapping` built from the mapping file's entries."""

    entries: Mapping[tuple[str, str], SpecPinEntry]

    def entry_for(self, project: str, thread_id: str) -> SpecPinEntry | None:
        return self.entries.get((project, thread_id))


_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_MAP_REL = Path("spec") / "process" / "spec_pin_map.yaml"
_ENTRY_KEYS: tuple[str, ...] = ("project", "thread", "spec_id", "repo", "path")


def default_map_path() -> Path:
    """The in-repo ``spec/process/spec_pin_map.yaml`` the composition root loads."""
    return _REPO_ROOT / _DEFAULT_MAP_REL


def _validate_path(path: str) -> str | None:
    """Return why *path* is not a usable repo-relative POSIX path, or ``None``."""
    if "\\" in path:
        return "uses a backslash (write a POSIX path)"
    if path.startswith("/"):
        return "is absolute (write a path relative to the repo root)"
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "has an empty, '.' or '..' component"
    return None


def parse_mapping(data: object, *, source: str = "<mapping>") -> TableMapping:
    """Validate a parsed mapping document and build a :class:`TableMapping`.

    Strict, like the obligations manifest: the top level is a mapping whose
    only key is ``entries`` (a list); every entry carries exactly the five
    :data:`_ENTRY_KEYS` as non-empty strings; ``path`` is repo-relative
    POSIX; ``(project, thread)`` is unique. Any deviation raises
    :class:`SpecPinMapError` (pinned by ``tests/test_spec_pin_mapping.py``).
    """
    if not isinstance(data, dict):
        raise SpecPinMapError(f"{source}: top level must be a mapping with an `entries` list")
    extra = set(data) - {"entries"}
    if extra:
        raise SpecPinMapError(f"{source}: unknown top-level keys {sorted(extra)}")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise SpecPinMapError(f"{source}: `entries` must be a list")
    entries: dict[tuple[str, str], SpecPinEntry] = {}
    for index, raw in enumerate(raw_entries):
        where = f"{source}: entries[{index}]"
        if not isinstance(raw, dict):
            raise SpecPinMapError(f"{where} must be a mapping")
        keys = set(raw)
        if keys != set(_ENTRY_KEYS):
            missing = sorted(set(_ENTRY_KEYS) - keys)
            unknown = sorted(keys - set(_ENTRY_KEYS))
            raise SpecPinMapError(f"{where}: missing keys {missing}, unknown keys {unknown}")
        values: dict[str, str] = {}
        for key in _ENTRY_KEYS:
            value = raw[key]
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise SpecPinMapError(
                    f"{where}: `{key}` must be a non-empty string without surrounding space"
                )
            values[key] = value
        bad_path = _validate_path(values["path"])
        if bad_path is not None:
            raise SpecPinMapError(f"{where}: `path` {values['path']!r} {bad_path}")
        entry = SpecPinEntry(**values)
        key_pair = (entry.project, entry.thread)
        if key_pair in entries:
            raise SpecPinMapError(f"{where}: duplicate (project, thread) = {key_pair!r}")
        entries[key_pair] = entry
    return TableMapping(entries=entries)


class _DuplicateKeyError(yaml.constructor.ConstructorError):
    """A mapping node repeats a key (raised by :class:`_UniqueKeySafeLoader`)."""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that refuses a repeated key in any mapping node.

    Plain ``safe_load`` keeps the last occurrence silently, so a second
    ``entries: []`` would erase a populated table and a repeated row field
    would replace the earlier value — both after the fact, where
    :func:`parse_mapping` can no longer see them. Pinned by
    ``tests/test_spec_pin_mapping.py::test_loader_refuses_duplicate_yaml_keys``.
    """

    def construct_mapping(self, node, deep=False):  # type: ignore[no-untyped-def]
        if isinstance(node, yaml.MappingNode):
            seen: set[object] = set()
            for key_node, _value_node in node.value:
                key = self.construct_object(key_node, deep=True)  # type: ignore[no-untyped-call]
                try:
                    duplicate = key in seen
                except TypeError:  # unhashable key: left to SafeLoader's own handling
                    continue
                if duplicate:
                    raise _DuplicateKeyError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_mapping(path: Path | None = None) -> TableMapping:
    """Load and validate the mapping file — fail-loud on any deviation (design D-1).

    ``path`` is a test-only seam; the composition root calls this with no
    argument so the in-repo :func:`default_map_path` is loaded (same rule as
    :func:`spirrow_mindwire.obligations.load_manifest`: no per-host override).
    """
    target = path or default_map_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise SpecPinMapError(f"{target}: cannot read mapping file: {exc}") from exc
    try:
        data = yaml.load(raw, Loader=_UniqueKeySafeLoader)
    except _DuplicateKeyError as exc:
        raise SpecPinMapError(f"{target}: duplicate YAML key: {exc}") from exc
    except yaml.YAMLError as exc:
        raise SpecPinMapError(f"{target}: YAML parse error: {exc}") from exc
    return parse_mapping(data, source=str(target))


# ---------------------------------------------------------------------------
# Resolving an entry against a clone (design D-3)
# ---------------------------------------------------------------------------

_GIT_TIMEOUT_S = 120.0
_HEX40 = re.compile(r"[0-9a-f]{40}")
_FRONT_MATTER = re.compile(r"\A---\r?\n(?P<body>.*?)\r?\n---\r?\n?", re.DOTALL)
_ORIGIN_MAIN_REF = "refs/remotes/origin/main"


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    """Run git in *clone*; ``None`` when git could not be run or timed out."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(clone),
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_text(clone: Path, *args: str) -> str | None:
    """Stripped stdout of a successful git call, else ``None``."""
    proc = _git(clone, *args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip()


def origin_basename(url: str) -> str:
    """Basename of a remote URL with ``.git`` stripped — the reader's step-7 rule.

    Mirrors ``_origin_basename`` in ``spec/design/verify.py`` so the writer
    and the reader agree on what ``repo`` means.
    """
    url = url.strip().rstrip("/")
    tail = url.rsplit("/", 1)[-1]
    tail = tail.rsplit(":", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-4]
    return tail


def front_matter_spec_id(text: str) -> str | None:
    """The ``spec_id`` string of a leading ``---`` YAML front-matter, else ``None``."""
    match = _FRONT_MATTER.match(text)
    if match is None:
        return None
    try:
        data = yaml.safe_load(match.group("body"))
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("spec_id")
    return value if isinstance(value, str) and value else None


def resolve_entry(
    clone: Path,
    entry: SpecPinEntry,
    *,
    pinned_at: str | None = None,
) -> dict[str, object]:
    """Build the resolved pin for *entry* on *clone*, or raise :class:`PinDispatchAbortError`.

    The single resolution routine shared by :class:`SpecPinWriter` and the
    ``check`` CLI (design v4 Obj-3-1): for the same entry and the same git
    state both run the same checks. A passing check does not guarantee a
    later dispatch passes — main can change and the dispatch-time fetch can
    fail — so the writer resolves again on every dispatch (design v5 Obj-4-2).

    Steps, in order (design D-3 + Obj-1-2); each failure aborts with its own
    cause, pinned by the matching test in ``tests/test_spec_pin_mapping.py``:

    1. ``branch`` = ``git rev-parse --abbrev-ref HEAD``; ``HEAD`` / empty /
       failure aborts (the reader would answer ``DETACHED_HEAD``).
    2. ``repo`` = basename of ``origin``; must equal ``entry.repo``.
    3. fetch ``origin``'s main into ``refs/remotes/origin/main`` exactly once;
       ``commit`` = that ref. A failed fetch aborts.
    4. ``blob_sha`` = ``git rev-parse <commit>:<path>``; failure aborts.
    5. ``git cat-file -t <commit>:<path>`` must be ``blob``.
    6. the blob's front-matter ``spec_id`` must equal ``entry.spec_id``.
    """

    def abort(cause: str) -> PinDispatchAbortError:
        return PinDispatchAbortError(
            spec_id=entry.spec_id,
            path=entry.path,
            cause=cause,
            thread_id=entry.thread,
            project=entry.project,
        )

    branch = _git_text(clone, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        raise abort(
            "the clone has no current branch (detached HEAD or git failure), "
            "so the pin's `branch` cannot be set"
        )
    origin_url = _git_text(clone, "remote", "get-url", "origin")
    if origin_url is None:
        raise abort("the clone has no readable `origin` remote, so its repo cannot be checked")
    repo = origin_basename(origin_url)
    if repo != entry.repo:
        raise abort(f"the clone's origin is repo {repo!r}, not the mapped repo {entry.repo!r}")
    fetch = _git(clone, "fetch", "origin", f"+refs/heads/main:{_ORIGIN_MAIN_REF}")
    if fetch is None or fetch.returncode != 0:
        raise abort("fetching origin's main failed, so the spec's commit cannot be determined")
    commit = _git_text(clone, "rev-parse", "--verify", f"{_ORIGIN_MAIN_REF}^{{commit}}")
    if commit is None or not _HEX40.fullmatch(commit):
        raise abort("origin/main could not be resolved to a commit after the fetch")
    object_ref = f"{commit}:{entry.path}"
    blob_sha = _git_text(clone, "rev-parse", "--verify", object_ref)
    if blob_sha is None or not _HEX40.fullmatch(blob_sha):
        raise abort(f"the path is not on origin/main (commit {commit}); spec not on origin/main")
    object_type = _git_text(clone, "cat-file", "-t", object_ref)
    if object_type != "blob":
        raise abort(
            f"the path on origin/main (commit {commit}) is a {object_type or 'unreadable object'}, "
            "not a file (blob)"
        )
    content = _git(clone, "cat-file", "blob", object_ref)
    if content is None or content.returncode != 0:
        raise abort(f"the blob at origin/main (commit {commit}) could not be read")
    found = front_matter_spec_id(content.stdout.decode("utf-8", errors="replace"))
    if found != entry.spec_id:
        shown = repr(found) if found is not None else "no front-matter `spec_id`"
        raise abort(
            f"the file at origin/main (commit {commit}) declares {shown}, "
            f"not the mapped spec_id {entry.spec_id!r}"
        )
    return build_resolved_pin(
        spec_id=entry.spec_id,
        thread_id=entry.thread,
        repo=repo,
        branch=branch,
        path=entry.path,
        blob_sha=blob_sha,
        commit=commit,
        pinned_at=pinned_at,
    )


def _utc_now_iso_z() -> str:
    """ISO-8601 UTC with a literal ``Z`` suffix — the §3-C canonical form."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_bootstrap_pin(
    *,
    thread_id: str,
    pinned_by: str = DISPATCHER_PINNED_BY,
    pinned_at: str | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    """Build the pin dict for a bootstrap-mode pin (§3-B, §3-C).

    The result serialises to YAML that mirrors §3-C's canonical bootstrap
    example: ``schema_version: 1`` / ``mode: bootstrap`` / ``pinned_at`` /
    ``pinned_by`` / optional ``reason``. The 7 resolved-form fields are
    NOT present — including any of them would fire ``PROHIBITED_FIELD``
    at the reader (§3-A).
    """
    pin: dict[str, object] = {
        "schema_version": 1,
        "mode": "bootstrap",
        "pinned_at": pinned_at or _utc_now_iso_z(),
        "pinned_by": pinned_by,
    }
    if reason is None:
        reason = f"no spec-pin mapping for thread {thread_id} at dispatch time"
    pin["reason"] = reason
    return pin


def build_resolved_pin(
    *,
    spec_id: str,
    thread_id: str,
    repo: str,
    branch: str,
    path: str,
    blob_sha: str,
    commit: str,
    pinned_at: str | None = None,
    pinned_by: str = DISPATCHER_PINNED_BY,
) -> dict[str, object]:
    """Build the pin dict for a resolved-mode pin (§3-A, §3-C).

    ``mode`` is deliberately not written: §3-A declares it optional with
    default ``resolved``, and omitting it keeps the pin byte-identical to
    pre-SPEC-2026-09-20 resolved pins the reader also accepts.
    """
    return {
        "schema_version": 1,
        "spec_id": spec_id,
        "thread": thread_id,
        "repo": repo,
        "branch": branch,
        "path": path,
        "blob_sha": blob_sha,
        "commit": commit,
        "pinned_at": pinned_at or _utc_now_iso_z(),
        "pinned_by": pinned_by,
    }


def pin_yaml_bytes(pin: Mapping[str, object]) -> bytes:
    """Render a pin dict to the bytes we write to `.mindwire/pin`.

    ``sort_keys=False`` preserves the caller's key order (the field order
    mirrors the §3-C example, which is what a human reader will compare
    against). ``default_flow_style=False`` forces block-style YAML — the
    reader's `_resolve_pin` uses `yaml.safe_load` and accepts either, but
    block style is what §3-C shows.
    """
    text = yaml.safe_dump(dict(pin), sort_keys=False, default_flow_style=False)
    return text.encode("utf-8")


def _atomic_write(path: Path, data: bytes) -> None:
    """Write bytes to *path* atomically, safe under concurrent writers.

    Two-step atomic replace: (1) create a per-writer unique temporary
    file in ``path.parent``, write to it in full, then (2) ``os.replace``
    it over ``path``. The rename is atomic on POSIX and on NTFS for
    same-directory renames.

    Uniqueness of the tmp file (via :func:`tempfile.mkstemp` with a
    process- and call-unique suffix) is load-bearing under concurrent
    writers (PR-review #335 round-3 finding): a hardcoded
    ``pin.tmp`` name lets two processes racing to write open the SAME
    tmp path — process A then renames tmp to ``path`` while process B
    is still writing to it, and the reader sees a torn or interleaved
    file. Per-writer tmp names uncouple the writers so each ``replace``
    installs whichever writer's own COMPLETE tmp file happened to
    finish last, and the reader sees at worst one writer's whole pin.

    Failure cleanup: if writing the tmp file raises, the leftover tmp
    is removed. ``.mindwire/`` is ``.gitignore``d (SPEC-2026-08-11
    D-5), so a crash between mkstemp and unlink leaves the tmp inside
    the untracked pin directory; a subsequent successful write will
    not reuse the name (mkstemp is unique per call).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pin.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        # os.replace is atomic on both POSIX and NTFS for same-dir renames.
        os.replace(tmp_path, path)
    except BaseException:
        # Clean up the tmp file on any failure so a crashed writer does
        # not leak files into the pin directory. Ignore secondary
        # errors from the cleanup itself — the primary exception is
        # re-raised.
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@dataclass(frozen=True)
class SpecPinWriter:
    """The pin writer the dispatcher calls before an implementer / naysayer dispatch.

    - ``pin_target_dir``: the clone whose ``./.mindwire/pin`` is the output
      file — the SDK invoke's cwd, i.e. ``loop.repo_dir``. A resolved pin is
      also computed in this clone (design D-3): ``branch``, ``repo``,
      ``commit`` and ``blob_sha`` all come from it, because it is the clone
      the reader will check the pin against.
    - ``mapping`` (default :data:`EMPTY_MAPPING`): the (project, thread) →
      :class:`SpecPinEntry` table. Production loads it from
      ``spec/process/spec_pin_map.yaml`` (:func:`load_mapping`).

    ``write_before_dispatch(role, thread_id, project=...)`` is the single call
    site:

    - role outside :data:`_PIN_REQUIRED_ROLES` (proposer): no-op.
    - no entry for ``(project, thread_id)``: a bootstrap pin is written.
    - an entry: :func:`resolve_entry` builds the resolved pin, or raises
      :class:`PinDispatchAbortError` and no pin is written (design D-4, never
      degrade to bootstrap — msg-3991 objection 3).

    Concurrency note: two concurrent dispatches on the same
    ``pin_target_dir`` would race the file. Within-process races are
    prevented by higher layers (the T13 dispatcher serialises per-session,
    I9 FIFO). Cross-process races (two loops on one clone) are a
    configuration error the deployment layer prevents; :func:`_atomic_write`
    still uses a per-writer unique tmp filename so a reader observes at worst
    one writer's whole pin (PR-review #335 round-3).
    """

    pin_target_dir: Path
    mapping: SpecPinMapping = EMPTY_MAPPING

    async def write_before_dispatch_async(
        self, role: Role, thread_id: str, *, project: str
    ) -> None:
        """Async wrapper around :meth:`write_before_dispatch` for asyncio callers.

        The write (and, for a mapped thread, the git calls including one
        fetch) is blocking I/O; :func:`asyncio.to_thread` runs it on the
        default executor so the event loop is not stalled (PR-review #335
        round-4). ``asyncio.to_thread`` re-raises the sync exception in the
        awaiting coroutine, so a :class:`PinDispatchAbortError` still stops the
        dispatch (``tests/test_spec_pin.py::test_write_before_dispatch_async_propagates_abort``),
        and the await returns only after the pin is on disk.
        """
        await asyncio.to_thread(self.write_before_dispatch, role, thread_id, project=project)

    def write_before_dispatch(self, role: Role, thread_id: str, *, project: str) -> None:
        """Write ``.mindwire/pin`` before an implementer / naysayer dispatch."""
        if role not in _PIN_REQUIRED_ROLES:
            return
        entry = self.mapping.entry_for(project, thread_id)
        if entry is None:
            pin = build_bootstrap_pin(thread_id=thread_id)
            self._write(pin)
            logger.debug(
                "wrote bootstrap `.mindwire/pin` for thread %s/%s (role=%s)",
                project,
                thread_id,
                role.value,
            )
            return
        pin = resolve_entry(self.pin_target_dir, entry)
        self._write(pin)
        logger.info(
            "wrote resolved `.mindwire/pin` for thread %s/%s: spec_id=%s commit=%s blob=%s",
            project,
            thread_id,
            entry.spec_id,
            pin["commit"],
            pin["blob_sha"],
        )

    def _write(self, pin: Mapping[str, object]) -> None:
        target = self.pin_target_dir / _PIN_RELATIVE_PATH
        _atomic_write(target, pin_yaml_bytes(pin))


def _check_main(argv: list[str] | None = None) -> int:
    """``python -m spirrow_mindwire.spec_pin check`` — dry-run one entry (design v4/v5).

    Builds the full :class:`SpecPinEntry` from the five flags and runs
    :func:`resolve_entry` on ``--clone`` — the same routine the writer runs —
    without writing ``.mindwire/pin``. ``--repo`` is the EXPECTED repo name
    (the entry's ``repo``); ``--clone`` is the local directory. Exit 0 prints
    the resolved pin YAML on stdout; exit 1 prints the abort cause on stderr;
    a missing flag is an argparse error (exit 2). Note that the check runs
    the same ``git fetch`` of origin's main that the writer does.
    """
    parser = argparse.ArgumentParser(prog="python -m spirrow_mindwire.spec_pin")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="resolve one mapping entry without writing the pin")
    check.add_argument("--clone", required=True, type=Path, help="local clone directory")
    for key in _ENTRY_KEYS:
        flag = "--" + key.replace("_", "-")
        check.add_argument(flag, required=True, dest=key, help=f"the entry's `{key}`")
    args = parser.parse_args(argv)
    values = {key: getattr(args, key) for key in _ENTRY_KEYS}
    try:
        parse_mapping({"entries": [values]}, source="<check arguments>")
        pin = resolve_entry(args.clone, SpecPinEntry(**values))
    except SpecPinMapError as exc:
        print(f"check: invalid entry: {exc}", file=sys.stderr)
        return 2
    except PinDispatchAbortError as exc:
        print(f"check: FAILED: {exc.cause}", file=sys.stderr)
        return 1
    sys.stdout.write(pin_yaml_bytes(pin).decode("utf-8"))
    return 0


__all__ = [
    "DISPATCHER_PINNED_BY",
    "EMPTY_MAPPING",
    "PinDispatchAbortError",
    "SpecPinEntry",
    "SpecPinError",
    "SpecPinMapError",
    "SpecPinMapping",
    "SpecPinWriter",
    "TableMapping",
    "build_bootstrap_pin",
    "build_resolved_pin",
    "default_map_path",
    "load_mapping",
    "parse_mapping",
    "pin_yaml_bytes",
    "resolve_entry",
]


if __name__ == "__main__":  # pragma: no cover - exercised through _check_main in tests
    raise SystemExit(_check_main())
