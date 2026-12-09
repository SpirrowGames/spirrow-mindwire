"""CLI: ``python -m spirrow_mindwire.settled_close`` (also ``mindwire settled-close``).

Two modes (T-done-disposition-auto-close msg-8455 §2 6-2 / 6-3):

* ``--dry-run [--include-legacy] [--projects a,b] [--format json|table]`` — read only, whatever
  the configuration says. The MCP client is wrapped in a read-only allowlist
  (:data:`~.runner.READ_TOOLS`), so a close cannot be sent from this mode even by mistake.
* ``--tick --projects a,b`` — the sweep's once-per-tick call. When ``sweep.json``'s
  ``settled_close.enabled`` is not ``true`` it prints ``{"enabled": false, ...}`` and returns
  **before any MCP client exists**: a disabled tick makes no call at all. Enabled, it closes
  through an allowlist of :data:`~.runner.CLOSE_TOOLS`.

Projects default to every project ``sweep.json`` names (:func:`~.config.sweep_projects`). That is
not the whole chatroom; a full inventory passes ``--projects`` with the dashboard's set.

Output is ASCII on stdout. Exit ``0`` the pass ran; ``1`` it could not run (bad configuration,
empty project list, a crash); nothing is closed in the ``1`` case.

After the pass, whatever its outcome, one more stdout line follows the report: ``settled_close
provenance {json}`` (T-settled-close-provenance-probe-log, msg-11088 / Bohr msg-11110 D-3). It
says which checkout this process was imported from and what the protection judge *in memory*
answers for five fixed inputs (:data:`PROBE_INPUTS`), so a reader of the sweep log can tell
whether the running code protects ``product_owner`` owners (PR #615) without trusting the files
on disk. The judge is taken from :mod:`.classify` once per run and the pass and the probe both
call that one object. The line starts with ``s``, so the sweep's ``{``-line report pick
(``Get-ProbeJsonLine``) is unchanged; ``deploy/lib/SettledClose.ps1`` copies it to the sweep log.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from ..config import load_settings
from ..magickit.client import StreamableHttpChatroomMcp
from ..magickit.read_only import ReadOnlyMcp
from .config import SettledCloseConfig, parse_settled_close_config, sweep_projects
from .runner import CLOSE_TOOLS, READ_TOOLS, PassReport, ProtectedJudge, render_table, run_pass

#: The :mod:`.classify` module object itself. The package re-exports a *function* named
#: ``classify``, so ``from . import classify`` would bind that function, not the module.
_classify_module = importlib.import_module(f"{__package__}.classify")

_reconfigure_err = getattr(sys.stderr, "reconfigure", None)
if _reconfigure_err is not None:
    _reconfigure_err(errors="backslashreplace")


def _load_sweep(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    sweep = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(sweep, dict):
        raise ValueError("sweep.json must be an object")
    return sweep


def _projects(args: argparse.Namespace, sweep: dict[str, Any]) -> list[str]:
    if args.projects:
        return sorted({p.strip() for p in args.projects.split(",") if p.strip()})
    return sweep_projects(sweep)


async def _pass(
    args: argparse.Namespace,
    config: SettledCloseConfig,
    projects: list[str],
    enabled: bool,
    judge: ProtectedJudge,
) -> PassReport:
    inner = StreamableHttpChatroomMcp(args.url)
    mcp = ReadOnlyMcp(inner, CLOSE_TOOLS if enabled else READ_TOOLS, label="settled_close")
    return await run_pass(
        mcp,
        projects=projects,
        config=config,
        enabled=enabled,
        include_legacy=args.include_legacy,
        roster=dict(load_settings().conductor.roster),
        now=datetime.now(UTC),
        protected=judge,
    )


def run(args: argparse.Namespace) -> int:
    """One settled_close run, then the provenance line (msg-11088 1 / msg-11110 D-2, D-3).

    The protection judge is read from the :mod:`.classify` module attribute exactly here, once,
    and the pass and the probe both call that one object, so a patched or reloaded attribute is
    what both of them see (pinned by ``tests/test_settled_close_provenance.py::
    test_the_pass_and_the_probe_call_the_same_judge_object``). ``cli.py``'s ``settled-close``
    command reaches this function too, so both entry points print the line.
    """
    judge: ProtectedJudge = _classify_module.is_protected_owner
    try:
        return _run(args, judge)
    finally:
        emit_provenance(judge)


def _run(args: argparse.Namespace, judge: ProtectedJudge) -> int:
    try:
        sweep = _load_sweep(args.sweep_config)
        config = parse_settled_close_config(sweep)
        if args.tick and not config.enabled:
            # Returns before any MCP client is built: a disabled tick calls nothing.
            print(json.dumps({"phase": "settled_close", "enabled": False, "close_calls": 0}))
            return 0
        projects = _projects(args, sweep)
        if not projects:
            raise ValueError("no project to read: pass --projects or a sweep.json naming some")
        report = asyncio.run(_pass(args, config, projects, enabled=bool(args.tick), judge=judge))
    except Exception as exc:  # top-level guard: the sweep must not hang on us
        print(json.dumps({"phase": "settled_close", "error": str(exc)}, ensure_ascii=True))
        print(f"settled_close: pass failed: {exc!r}", file=sys.stderr)
        return 1
    if args.format == "table":
        sys.stdout.buffer.write(render_table(report).encode("utf-8"))
    else:
        print(json.dumps(report.as_dict(), ensure_ascii=True, sort_keys=True))
    return 0


# --- provenance line (T-settled-close-provenance-probe-log) -------------------------------------

PROVENANCE_PREFIX: Final = "settled_close provenance "
UNKNOWN: Final = "unknown"
PROBE_ERROR: Final = "error"
GIT_TIMEOUT_SECONDS: Final = 5
_SHA_RE = re.compile(r"[0-9a-f]{40}")
#: An owner :func:`~.classify.is_human_name` answers ``False`` for, and one it answers ``True``
#: for (pinned by ``tests/test_settled_close_provenance.py::test_the_probe_names_are_what_
#: is_human_name_says``).
PROBE_AGENT_OWNER: Final = "settled-close-probe"
PROBE_HUMAN_OWNER: Final = "human"
#: An ``independence_class`` that has nothing to do with the human (a real registry value).
PROBE_AGENT_CLASS: Final = "main-chain"
#: msg-11088 item 4: each input makes exactly one protection key true (input 5: none).
#: ``(key, owner, allowed_roles, independence_class)``.
PROBE_INPUTS: Final[tuple[tuple[str, str, tuple[str, ...], str], ...]] = (
    ("1", PROBE_AGENT_OWNER, ("product_owner",), PROBE_AGENT_CLASS),
    ("2", PROBE_AGENT_OWNER, ("human",), PROBE_AGENT_CLASS),
    ("3", PROBE_AGENT_OWNER, (), "human"),
    ("4", PROBE_HUMAN_OWNER, (), PROBE_AGENT_CLASS),
    ("5", PROBE_AGENT_OWNER, (), PROBE_AGENT_CLASS),
)
#: What the judge must answer for :data:`PROBE_INPUTS` when PR #615's protection is in force.
PROBE_EXPECTED: Final = {"1": True, "2": True, "3": True, "4": True, "5": False}

#: git-status(1) "Short Format" XY pairs, listed in full (Bohr msg-11114). Anything else is a
#: format we cannot read and makes ``src_dirty`` ``"unknown"``.
_PORCELAIN_V1_XY: Final = frozenset(
    {x + y for x in "MTARC" for y in " MTD"}
    | {" M", " T", " D", " A", " R", " C", "D "}
    | {"DD", "AU", "UD", "UA", "DU", "AA", "UU", "??", "!!"}
)


def run_probe(judge: ProtectedJudge) -> dict[str, bool | str]:
    """The judge's answer for each :data:`PROBE_INPUTS`; ``"error"`` where it raised."""
    out: dict[str, bool | str] = {}
    for key, owner, roles, independence_class in PROBE_INPUTS:
        identity = {"allowed_roles": list(roles), "independence_class": independence_class}
        try:
            out[key] = bool(judge(owner, identity))
        except Exception:
            out[key] = PROBE_ERROR
    return out


def _git(checkout: Path, *argv: str) -> bytes | None:
    """git's stdout, or ``None`` when it did not run, timed out or exited non-zero."""
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), *argv],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not isinstance(done.stdout, bytes):
        return None
    return done.stdout


def parse_head(stdout: bytes | None) -> str:
    """``git rev-parse HEAD``'s sha, or ``"unknown"`` for anything but one 40-hex line."""
    if stdout is None:
        return UNKNOWN
    try:
        text = stdout.decode("ascii")
    except UnicodeDecodeError:
        return UNKNOWN
    text = text[:-1] if text.endswith("\n") else text
    return text if _SHA_RE.fullmatch(text) else UNKNOWN


def parse_src_dirty(stdout: bytes | None) -> bool | str:
    """Read ``git status --porcelain=v1 -z``; anything not in that format is ``"unknown"``.

    The order is Bohr msg-11114's: only a zero-length output is clean (``false``); output that
    does not end in NUL, a record that is not ``XY<space><path>``, an ``XY`` outside
    :data:`_PORCELAIN_V1_XY`, or a rename/copy without its source path is ``"unknown"``.
    """
    if stdout is None:
        return UNKNOWN
    if stdout == b"":
        return False
    if not stdout.endswith(b"\0"):
        return UNKNOWN
    fields = stdout[:-1].split(b"\0")
    i = 0
    while i < len(fields):
        rec = fields[i]
        if len(rec) < 4 or rec[2:3] != b" ":
            return UNKNOWN
        try:
            xy = rec[:2].decode("ascii")
        except UnicodeDecodeError:
            return UNKNOWN
        if xy not in _PORCELAIN_V1_XY:
            return UNKNOWN
        i += 1
        if "R" in xy or "C" in xy:
            if i >= len(fields) or not fields[i]:
                return UNKNOWN
            i += 1
    return True


def find_checkout(pkg_file: Path) -> Path | None:
    """The nearest directory above ``pkg_file`` holding ``.git`` (a dir, or a worktree's file)."""
    start = pkg_file.parent
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def build_provenance(
    judge: ProtectedJudge, *, module_file: str, pkg_file: str, exe: str
) -> dict[str, Any]:
    """The provenance record (msg-11088 2-4). ``probe`` is the evidence; the rest is support."""
    pkg = Path(pkg_file).resolve()
    record: dict[str, Any] = {
        "probe": run_probe(judge),
        "module": str(Path(module_file).resolve()),
        "pkg": str(pkg),
        "exe": exe,
    }
    checkout = find_checkout(pkg)
    if checkout is None:
        record.update(checkout=UNKNOWN, head=UNKNOWN, src_dirty=UNKNOWN)
        return record
    record["checkout"] = str(checkout)
    record["head"] = parse_head(_git(checkout, "rev-parse", "HEAD"))
    # ``--untracked-files=all`` overrides a ``status.showUntrackedFiles=no`` config, so an
    # untracked source file (which can change what is imported) is never read as clean. Pinned by
    # tests/test_settled_close_provenance.py::
    #     test_3b_an_untracked_src_file_is_dirty_whatever_the_config
    record["src_dirty"] = parse_src_dirty(
        _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "src")
    )
    return record


def emit_provenance(judge: ProtectedJudge) -> None:
    """Print the provenance line. Never raises: a failure here prints nothing and the run's own
    return value or exception goes through (pinned by ``tests/test_settled_close_provenance.py::
    test_a_failing_provenance_build_leaves_the_exit_code_alone``)."""
    try:
        module_file = sys.modules["spirrow_mindwire.settled_close"].__file__
        pkg_file = sys.modules["spirrow_mindwire"].__file__
        record = build_provenance(
            judge,
            module_file=str(module_file),
            pkg_file=str(pkg_file),
            exe=str(sys.executable),
        )
        line = PROVENANCE_PREFIX + json.dumps(record, ensure_ascii=True, sort_keys=True)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except BaseException:  # the line is support only: it must never change the run
        return


def add_arguments(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="read only, whatever the config says")
    mode.add_argument(
        "--tick", action="store_true", help="the sweep's call: nothing at all unless enabled"
    )
    parser.add_argument("--include-legacy", action="store_true", help="sort null-disposition heads")
    parser.add_argument("--projects", default="", help="comma-separated (default: sweep.json's)")
    parser.add_argument("--sweep-config", type=Path, default=None, help="sweep.json")
    parser.add_argument("--format", choices=("json", "table"), default="json")
    parser.add_argument("--url", default=None, help="magickit MCP URL (default: in-code/env)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
