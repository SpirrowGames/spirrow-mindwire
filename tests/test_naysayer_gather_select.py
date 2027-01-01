"""PR 1b: which code the gate attaches for a PR head (msg-15918 selection, msg-15919 fixes)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer import gather_select as gs
from spirrow_mindwire.naysayer.repo_read import RepoReader, RepoSource, git_runner


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        _git(root, "init", "-q", "-b", "main")
        _git(root, "config", "user.email", "t@example.invalid")
        _git(root, "config", "user.name", "t")
        _git(root, "config", "core.autocrlf", "false")

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
            _git(self.root, "add", name)
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "c")
        return _git(self.root, "rev-parse", "HEAD").strip()


def _select(
    tmp_path: Path,
    before: dict[str, str],
    after: dict[str, str],
    eligible: Callable[[str], bool] | None = None,
) -> list[at.SpanRequest]:
    repo = Repo(tmp_path / "r")
    base = repo.commit(before)
    head = repo.commit(after)
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    reader = RepoReader([RepoSource("head", git_dir, head)])
    return gs.select_spans(
        diff,
        sha=head,
        read_lines=lambda p: reader.pinned_lines("head", p),
        run=git_runner(git_dir),
        eligible=eligible or (lambda _p: True),
    )


def _spans(reqs: Sequence[at.SpanRequest], prio: at.Priority) -> set[tuple[str, int, int]]:
    return {(r.path, r.start, r.end) for r in reqs if r.priority is prio}


TWO = "def first():\n    return 1\n\n\ndef second():\n    return 2\n"


def test_adjacent_unedited_function_not_selected(tmp_path: Path) -> None:
    reqs = _select(tmp_path, {"m.py": TWO}, {"m.py": TWO.replace("return 2", "return 3")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("m.py", 5, 6)}


def test_interior_deletion_selects_surviving_function(tmp_path: Path) -> None:
    src = "def f():\n    a = 1\n    b = 2\n    return a\n\n\ndef g():\n    return 0\n"
    reqs = _select(tmp_path, {"m.py": src}, {"m.py": src.replace("    b = 2\n", "")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("m.py", 1, 3)}


def test_whole_definition_deleted_next_to_unchanged_one(tmp_path: Path) -> None:
    pad = "".join(f"X{i} = {i}\n" for i in range(30))
    src = f"{pad}def gone():\n    return 1\n\n\ndef second():\n    return 2\n{pad}"
    after = src.replace("def gone():\n    return 1\n\n\n", "")
    reqs = _select(tmp_path, {"m.py": src}, {"m.py": after})
    changed = _spans(reqs, at.Priority.CHANGED_UNIT)
    # Context window only: second() (head lines 31-32) is not attached as the owner.
    assert changed == {("m.py", 10, 50)}
    # second's name is not searched: no caller span appears for it.
    assert not _spans(reqs, at.Priority.CALLER)


def test_changed_method_attaches_class_and_finds_method_only_caller(tmp_path: Path) -> None:
    cls = (
        "class Client:\n    def send(self):\n        return 1\n\n"
        "    def other(self):\n        pass\n"
    )
    use = "".join("\n" for _ in range(40)) + "def run(client):\n    client.send()\n"
    reqs = _select(
        tmp_path,
        {"c.py": cls, "u.py": use},
        {"c.py": cls.replace("return 1", "return 2")},
    )
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("c.py", 1, 6)}
    assert ("u.py", 22, 62) in _spans(reqs, at.Priority.CALLER)


def test_async_def_is_a_definition(tmp_path: Path) -> None:
    src = "X = 1\n\n\nasync def fetch():\n    return 1\n"
    reqs = _select(tmp_path, {"a.py": src}, {"a.py": src.replace("return 1", "return 2")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("a.py", 4, 5)}


def test_decorator_only_change_selects_the_definition(tmp_path: Path) -> None:
    src = "class K:\n    @staticmethod\n    def m():\n        return 1\n"
    reqs = _select(tmp_path, {"k.py": src}, {"k.py": src.replace("@staticmethod", "@classmethod")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("k.py", 1, 4)}


def test_module_level_config_edit_gets_context_range(tmp_path: Path) -> None:
    src = "".join(f"K{i} = {i}\n" for i in range(50))
    reqs = _select(tmp_path, {"cfg.py": src}, {"cfg.py": src.replace("K25 = 25", "K25 = 99")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("cfg.py", 6, 46)}


def test_non_python_file_gets_context_range(tmp_path: Path) -> None:
    src = "".join(f"int v{i} = {i};\n" for i in range(10))
    reqs = _select(tmp_path, {"a.cpp": src}, {"a.cpp": src.replace("v3 = 3", "v3 = 4")})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("a.cpp", 1, 24)}


def test_deleted_function_remaining_callers_appear(tmp_path: Path) -> None:
    lib = "def helper():\n    return 1\n\n\ndef keep():\n    return 2\n"
    use = "".join("\n" for _ in range(40)) + "helper()\n"
    reqs = _select(
        tmp_path,
        {"lib.py": lib, "use.py": use},
        {"lib.py": "def keep():\n    return 2\n"},
    )
    assert ("use.py", 21, 61) in _spans(reqs, at.Priority.CALLER)


def test_unreferenced_deleted_function_is_not_a_failure(tmp_path: Path) -> None:
    lib = "def zzz_unused():\n    return 1\n\n\ndef keep():\n    return 2\n"
    after = "def keep():\n    return 3\n"
    reqs = _select(tmp_path, {"lib.py": lib}, {"lib.py": after})
    # zzz_unused has no hits left (git grep exits 1): keep's change is still selected, and
    # the unowned boundary of the deletion adds its context window.
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("lib.py", 1, 21)}
    assert not _spans(reqs, at.Priority.CALLER)


def test_ignored_caller_is_not_attached(tmp_path: Path) -> None:
    lib = "def send():\n    return 1\n"
    reqs = _select(
        tmp_path,
        {"lib.py": lib, "vendor/x.py": "send()\n", "ok.py": "send()\n"},
        {"lib.py": lib.replace("return 1", "return 2")},
        eligible=lambda p: not p.startswith("vendor/"),
    )
    callers = {p for p, _s, _e in _spans(reqs, at.Priority.CALLER)}
    assert callers == {"ok.py"}


def test_ignored_changed_file_is_not_attached(tmp_path: Path) -> None:
    reqs = _select(
        tmp_path,
        {"vendor/m.py": TWO},
        {"vendor/m.py": TWO.replace("return 2", "return 3")},
        eligible=lambda p: not p.startswith("vendor/"),
    )
    assert reqs == []


def test_close_hits_are_merged(tmp_path: Path) -> None:
    lib = "def send():\n    return 1\n"
    use = "".join("\n" for _ in range(40)) + "send()\n\n\nsend()\n"
    reqs = _select(
        tmp_path,
        {"lib.py": lib, "u.py": use},
        {"lib.py": lib.replace("return 1", "return 2")},
    )
    assert {s for s in _spans(reqs, at.Priority.CALLER) if s[0] == "u.py"} == {("u.py", 21, 64)}


def test_real_grep_failure_raises() -> None:
    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(list(args), 128, b"", b"fatal")

    with pytest.raises(gs.GatherError):
        gs.grep_name(run, "a" * 40, "x")
