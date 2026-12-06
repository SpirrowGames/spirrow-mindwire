"""``mindwire hooks install`` / ``mindwire hooks doctor`` (D8', msg-11009 §1 / §3).

install
    Fills ``settings.template.json``'s ``<MINDWIRE_PYTHON>`` with
    ``Path(sys.executable).absolute()`` — never ``resolve()``: a virtualenv's ``python`` is
    often a symlink to the system interpreter, and following it would start a Python that
    cannot import this package. A relative or bare interpreter (``python``, ``python3``,
    ``py``) is refused. Before writing, the exact command string is run once with ``--check``
    from a fresh temporary cwd; if it fails, the settings file is left untouched and the exit
    is non-zero. Pinned by
    ``tests/test_hooks_install.py::test_install_keeps_the_symlink_path`` and
    ``tests/test_hooks_install.py::test_install_writes_nothing_when_the_check_fails``.

doctor
    Runs every hook command the settings actually hold, with ``--check --read``, from a fresh
    temporary cwd: import, config, and one ``session_list``. It never writes: Magickit's
    ``session_declare`` has no dry-run, so the write path is reported as unverified.
    Pinned by ``tests/test_hooks_install.py::test_doctor_reports_write_path_unverified``.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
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

Runner = Callable[[str, Path], "subprocess.CompletedProcess[str]"]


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
    return command.replace(PLACEHOLDER, python.as_posix())


def run_in_temp_cwd(command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=60, check=False
    )


def _verify(command: str, flags: str, runner: Runner) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="mindwire-hooks-") as tmp:
        return runner(f"{command} {flags}", Path(tmp))


def _is_ours(entry: Any) -> bool:
    return isinstance(entry, dict) and any(
        isinstance(h, dict) and MODULE in str(h.get("command", ""))
        for h in entry.get("hooks", [])
        if isinstance(entry.get("hooks"), list)
    )


def merged_settings(existing: dict[str, Any], command: str) -> dict[str, Any]:
    """``existing`` with our two hooks replaced (not duplicated); everything else kept."""
    template = load_template()
    out = dict(existing)
    hooks = dict(out.get("hooks") or {})
    for event in EVENTS:
        entries = [e for e in (hooks.get(event) or []) if not _is_ours(e)]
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
    result = _verify(command, "--check", runner)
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
            if not _is_ours(entry):
                continue
            for h in entry["hooks"]:
                cmd = str(h.get("command", ""))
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
        result = _verify(command, "--check --read", runner)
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
