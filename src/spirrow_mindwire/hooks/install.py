"""``mindwire hooks install`` / ``mindwire hooks doctor`` (D8', msg-11009 §1 / §3).

install
    Fills ``settings.template.json``'s ``<MINDWIRE_PYTHON>`` with
    ``Path(sys.executable).absolute()`` — never ``resolve()``: a virtualenv's ``python`` is
    often a symlink to the system interpreter, and following it would start a Python that
    cannot import this package. A relative or bare interpreter (``python``, ``python3``,
    ``py``) is refused. The interpreter is quoted with POSIX shell rules (``shlex.quote``), so
    ``$``, backticks and quotes in the path are literal. Assumption, not measured here: Claude
    Code hands a hook ``command`` to a POSIX shell (``sh`` on POSIX, Git Bash on Windows).
    Before writing, the command is parsed back (``hook_argv``) and its argv is run once with
    ``--check`` from a fresh temporary cwd, without a shell; if it fails, the settings file is
    left untouched and the exit is non-zero. Pinned by
    ``tests/test_hooks_install.py::test_install_keeps_the_symlink_path``,
    ``tests/test_hooks_install.py::test_install_writes_nothing_when_the_check_fails`` and
    ``tests/test_hooks_install.py::test_real_shell_keeps_metacharacters_literal``.
    Re-installing removes only our own child hooks; an unrelated child sharing an entry and
    the entry's ``matcher`` stay. Pinned by
    ``tests/test_hooks_install.py::test_install_keeps_unrelated_children_of_a_shared_entry``.

doctor
    For every installed command, only the exact form ``<quoted interpreter> -m
    spirrow_mindwire.hooks.session_declare`` is accepted; anything else (redirections, ``;``,
    wrappers) is reported as unsupported and never executed. An accepted command is run as an
    argv with ``--check --read`` from a fresh temporary cwd, without a shell: import, config,
    and one ``session_list``. It never writes: Magickit's ``session_declare`` has no dry-run,
    so the write path is reported as unverified. Pinned by
    ``tests/test_hooks_install.py::test_doctor_reports_write_path_unverified`` and
    ``tests/test_hooks_install.py::test_doctor_never_runs_an_unsupported_command``.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import Any

PLACEHOLDER = "<MINDWIRE_PYTHON>"
MODULE = "spirrow_mindwire.hooks.session_declare"
EVENTS = ("SessionStart", "SessionEnd")
BARE_NAMES = frozenset({"python", "python3", "py", "python.exe", "python3.exe", "py.exe"})
UNVERIFIED = "write path: unverified (session_declare has no dry-run; doctor never writes)"

Runner = Callable[[list[str], Path], "subprocess.CompletedProcess[str]"]


class InstallError(Exception):
    pass


def default_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def load_template() -> dict[str, Any]:
    text = (
        resources.files("spirrow_mindwire.hooks")
        .joinpath("settings.template.json")
        .read_text(encoding="utf-8")
    )
    data: dict[str, Any] = json.loads(text)
    return data


def interpreter_path(raw: str) -> Path:
    """The interpreter to bake in: absolute, not resolved. Raises on relative / bare."""
    if not raw or not raw.strip():
        raise InstallError("no interpreter path (sys.executable is empty)")
    if raw.strip().lower() in BARE_NAMES or not Path(raw).is_absolute():
        raise InstallError(f"interpreter must be an absolute path, got {raw!r}")
    return Path(raw).absolute()


def hook_command(python: Path) -> str:
    template = load_template()
    command: str = template["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    return command.replace(PLACEHOLDER, shlex.quote(python.as_posix()))


def hook_argv(command: str) -> list[str] | None:
    """argv of a supported hook command, or None. Supported = exactly what install writes."""
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return None
    if len(argv) != 3 or argv[1:] != ["-m", MODULE]:
        return None
    try:
        python = interpreter_path(argv[0])
    except InstallError:
        return None
    if hook_command(python) != command:
        return None
    return argv


def run_in_temp_cwd(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, shell=False, cwd=cwd, capture_output=True, text=True, timeout=60, check=False
    )


def _verify(argv: list[str], flags: list[str], runner: Runner) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="mindwire-hooks-") as tmp:
        return runner([*argv, *flags], Path(tmp))


def _is_ours(hook: Any) -> bool:
    return isinstance(hook, dict) and MODULE in str(hook.get("command", ""))


def merged_settings(existing: dict[str, Any], command: str) -> dict[str, Any]:
    """``existing`` with our two hooks replaced (not duplicated); everything else kept.

    Only our own child hooks are removed: an entry keeps its ``matcher`` and its unrelated
    children, and is dropped only when nothing but our hooks was in it.
    """
    template = load_template()
    out = dict(existing)
    hooks = dict(out.get("hooks") or {})
    for event in EVENTS:
        entries: list[Any] = []
        for entry in hooks.get(event) or []:
            children = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(children, list) or not any(_is_ours(h) for h in children):
                entries.append(entry)
                continue
            kept = [h for h in children if not _is_ours(h)]
            if kept:
                entries.append({**entry, "hooks": kept})
        for entry in template["hooks"][event]:
            filled = copy.deepcopy(entry)
            filled["hooks"][0]["command"] = command
            entries.append(filled)
        hooks[event] = entries
    out["hooks"] = hooks
    return out


def _read_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise InstallError(f"{path} is not a JSON object")
    return data


def install(
    settings: Path,
    *,
    executable: str | None = None,
    runner: Runner = run_in_temp_cwd,
    out: Any = None,
) -> int:
    out = out or sys.stdout
    try:
        command = hook_command(
            interpreter_path(sys.executable if executable is None else executable)
        )
        existing = _read_settings(settings)
    except (InstallError, ValueError) as exc:
        print(f"hooks install: refused: {exc}", file=sys.stderr)
        return 2
    argv = hook_argv(command)
    if argv is None:  # cannot happen for a path interpreter_path accepted; fail closed anyway
        print(f"hooks install: refused: cannot round-trip {command!r}", file=sys.stderr)
        return 2
    result = _verify(argv, ["--check"], runner)
    if result.returncode != 0:
        print(
            f"hooks install: the command failed from a temporary cwd (exit {result.returncode}); "
            f"{settings} left unchanged\n{result.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    settings.parent.mkdir(parents=True, exist_ok=True)
    tmp = settings.with_name(settings.name + ".mindwire-tmp")
    tmp.write_text(json.dumps(merged_settings(existing, command), indent=2) + "\n", "utf-8")
    os.replace(tmp, settings)
    print(f"hooks install: wrote SessionStart/SessionEnd to {settings}: {command}", file=out)
    return 0


def installed_commands(settings: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    hooks = settings.get("hooks") or {}
    for event in EVENTS:
        for entry in hooks.get(event) or []:
            children = entry.get("hooks") if isinstance(entry, dict) else None
            for h in children if isinstance(children, list) else []:
                cmd = str(h.get("command", "")) if isinstance(h, dict) else ""
                if MODULE in cmd and cmd not in seen:
                    seen.append(cmd)
    return seen


def doctor(settings: Path, *, runner: Runner = run_in_temp_cwd, out: Any = None) -> int:
    out = out or sys.stdout
    try:
        commands = installed_commands(_read_settings(settings))
    except (InstallError, ValueError) as exc:
        print(f"hooks doctor: cannot read {settings}: {exc}", file=sys.stderr)
        return 2
    if not commands:
        print(f"hooks doctor: no session_declare hook in {settings}", file=sys.stderr)
        return 1
    worst = 0
    for command in commands:
        argv = hook_argv(command)
        if argv is None:
            print(
                f"hooks doctor: {command}: UNSUPPORTED (not executed; only "
                f"'<interpreter> -m {MODULE}' is checked) — re-run `mindwire hooks install`",
                file=out,
            )
            worst = 1
            continue
        result = _verify(argv, ["--check", "--read"], runner)
        verdict = "ok" if result.returncode == 0 else f"FAILED (exit {result.returncode})"
        print(f"hooks doctor: {command}: {verdict}", file=out)
        for line in (result.stdout + result.stderr).strip().splitlines():
            print(f"  {line}", file=out)
        worst = worst or (0 if result.returncode == 0 else 1)
    print(f"hooks doctor: {UNVERIFIED}", file=out)
    return worst


def add_parser(sub: Any) -> None:
    p = sub.add_parser("hooks", help="Claude Code session hooks for interactive sessions (T45)")
    hsub = p.add_subparsers(dest="hooks_command", required=True)
    for name, text in (
        ("install", "write the SessionStart/SessionEnd hooks into Claude Code settings"),
        ("doctor", "run the installed hook commands with --check --read (never writes)"),
    ):
        q = hsub.add_parser(name, help=text)
        q.add_argument(
            "--settings",
            type=Path,
            default=None,
            help="Claude Code settings file (default ~/.claude/settings.json)",
        )


def run(args: argparse.Namespace) -> int:
    settings = args.settings or default_settings_path()
    if args.hooks_command == "install":
        return install(settings)
    return doctor(settings)
