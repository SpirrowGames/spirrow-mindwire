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

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            if text is None:
                _git(self.root, "rm", "-q", "--", name)
                continue
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
            _git(self.root, "add", name)
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "c")
        return _git(self.root, "rev-parse", "HEAD").strip()


def _select(
    tmp_path: Path,
    before: dict[str, str | None],
    after: dict[str, str | None],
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


def test_deleted_file_callers_are_searched(tmp_path: Path) -> None:
    # Obj-1 (PR round 1): a whole deleted file still contributes its removed names.
    lib = "def helper():\n    return 1\n"
    use = "from lib import helper\n\n\nx = helper()\n"
    reqs = _select(tmp_path, {"lib.py": lib, "use.py": use}, {"lib.py": None})
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == set()
    assert {r.path for r in reqs if r.priority is at.Priority.CALLER} == {"use.py"}


def test_deleted_file_respects_ignore_rules(tmp_path: Path) -> None:
    lib = "def helper():\n    return 1\n"
    use = "x = helper()\n"
    reqs = _select(
        tmp_path,
        {"gen/lib.py": lib, "use.py": use},
        {"gen/lib.py": None},
        eligible=lambda p: not p.startswith("gen/"),
    )
    assert reqs == []


def test_final_deletion_at_eof_is_kept() -> None:
    # Obj-2: the last row of the last hunk is a deletion.
    diff = "diff --git a/n.txt b/n.txt\n--- a/n.txt\n+++ b/n.txt\n@@ -1,3 +1,2 @@\n a\n b\n-c\n"
    (fc,) = gs.parse_changes(diff)
    assert fc.added == set()
    assert fc.boundaries == {2}


def test_deletion_is_not_consumed_by_next_zero_context_hunk() -> None:
    # Obj-2: with -U0, a deletion-only hunk is followed by an insertion-only hunk.
    diff = (
        "diff --git a/n.txt b/n.txt\n--- a/n.txt\n+++ b/n.txt\n"
        "@@ -2 +1,0 @@\n-old\n@@ -9,0 +9 @@\n+new\n"
    )
    (fc,) = gs.parse_changes(diff)
    assert fc.boundaries == {1}
    assert fc.added == {9}


def test_quoted_and_spaced_paths_are_decoded(tmp_path: Path) -> None:
    # Obj-3: real git output under the default core.quotePath, and a name with a space.
    reqs = _select(
        tmp_path,
        {"\u65e5.py": "def f():\n    return 1\n", "a b.py": "def g():\n    return 1\n"},
        {"\u65e5.py": "def f():\n    return 2\n", "a b.py": "def g():\n    return 2\n"},
    )
    assert _spans(reqs, at.Priority.CHANGED_UNIT) == {("\u65e5.py", 1, 2), ("a b.py", 1, 2)}


def test_header_path_forms() -> None:
    assert gs._header_path('+++ "b/\\346\\227\\245.py"', "b/") == "\u65e5.py"
    assert gs._header_path("+++ b/a b.py\t", "b/") == "a b.py"
    assert gs._header_path("+++ /dev/null", "b/") is None
    with pytest.raises(gs.GatherError):
        gs._header_path('+++ "b/\\9x"', "b/")


def test_search_budget_exhaustion_is_a_gather_error(tmp_path: Path) -> None:
    # Obj-5: search work is bounded before prompt fitting; exhaustion is a GatherError.
    repo = Repo(tmp_path / "r")
    base = repo.commit({"m.py": "def f():\n    return 1\n", "u.py": "f()\n" * 50})
    head = repo.commit({"m.py": "def f():\n    return 2\n"})
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    reader = RepoReader([RepoSource("head", git_dir, head)])

    def run_select(**kw: object) -> list[at.SpanRequest]:
        return gs.select_spans(
            diff,
            sha=head,
            read_lines=lambda p: reader.pinned_lines("head", p),
            run=git_runner(git_dir),
            eligible=lambda _p: True,
            **kw,  # type: ignore[arg-type]
        )

    with pytest.raises(gs.GatherError, match="output budget"):
        run_select(max_output_bytes=10)
    ticks = iter([0.0, 10.0])
    with pytest.raises(gs.GatherError, match="time budget"):
        run_select(max_seconds=5.0, clock=lambda: next(ticks))
    assert run_select()  # the defaults do not trip on an ordinary PR


def test_final_search_crossing_the_deadline_is_a_gather_error(tmp_path: Path) -> None:
    # PR round 2 Obj-2: the budget is checked during and after the last grep, not only before.
    import itertools

    repo = Repo(tmp_path / "r")
    base = repo.commit({"m.py": "def f():\n    return 1\n", "u.py": "f()\n"})
    head = repo.commit({"m.py": "def f():\n    return 2\n"})
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    reader = RepoReader([RepoSource("head", git_dir, head)])
    # started, the pre-grep check: in time; every later reading: past the budget.
    clock = itertools.chain([0.0, 0.0], itertools.repeat(10.0)).__next__
    timeouts: list[float] = []
    real = git_runner(git_dir)

    def run(args: Sequence[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
        return real(args, **kw)  # type: ignore[arg-type]

    with pytest.raises(gs.GatherError, match="time budget"):
        gs.select_spans(
            diff,
            sha=head,
            read_lines=lambda p: reader.pinned_lines("head", p),
            run=run,
            eligible=lambda _p: True,
            max_seconds=5.0,
            clock=clock,
        )
    assert timeouts == [5.0]  # the grep itself got only the remaining time


def test_deadline_crossed_while_merging_caller_ranges_is_a_gather_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR round 3 Obj-3: the clock is read again after the caller ranges are merged, so a
    # budget crossed during that final processing is still a GatherError.
    repo = Repo(tmp_path / "r")
    base = repo.commit({"m.py": "def f():\n    return 1\n", "u.py": "f()\n"})
    head = repo.commit({"m.py": "def f():\n    return 2\n"})
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    reader = RepoReader([RepoSource("head", git_dir, head)])
    now = [0.0]
    real_merge = gs._merge
    merged_callers = []

    def slow_merge(ranges: object) -> list[tuple[int, int]]:
        out = real_merge(ranges)  # type: ignore[arg-type]
        now[0] += 10.0  # every merge "takes" 10 s; only the caller merges run after `started`
        merged_callers.append(out)
        return out

    monkeypatch.setattr(gs, "_merge", slow_merge)
    with pytest.raises(gs.GatherError, match="time budget"):
        gs.select_spans(
            diff,
            sha=head,
            read_lines=lambda p: reader.pinned_lines("head", p),
            run=git_runner(git_dir),
            eligible=lambda _p: True,
            max_seconds=5.0,
            clock=lambda: now[0],
        )
    assert merged_callers  # the failure came from the final caller-range processing
