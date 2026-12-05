"""Tests for :mod:`spirrow_mindwire.naysayer.repo_read`.

Thread T-naysayer-reads-the-repo-read-only, PR-1 (repo-read core).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.naysayer import repo_read as rr
from spirrow_mindwire.naysayer.repo_read import (
    ReceivedRanges,
    RepoReadConfigError,
    RepoReader,
    RepoSource,
    ToolError,
    validate_path,
)

SUB_SHA = "1" * 40


def _rows(payload: object, key: str) -> list[dict[str, Any]]:
    assert isinstance(payload, dict)
    rows = payload[key]
    assert isinstance(rows, list)
    return rows


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        input=stdin,
        capture_output=True,
        check=True,
    )
    return out.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    (r / "src").mkdir()
    (r / "src" / "a.py").write_bytes("".join(f"line {i}\n" for i in range(1, 451)).encode())
    (r / "src" / "dash.txt").write_bytes(b"x\n--version here\n")
    (r / "Engine" / "Plugins" / "Marketplace" / "P").mkdir(parents=True)
    (r / "Engine" / "Plugins" / "Marketplace" / "P" / "m.cpp").write_text("secret\n")
    (r / "Engine" / "core.cpp").write_text("secret core\n")
    (r / "bin.dat").write_bytes(b"\x00\x01\x02")
    _git(r, "add", ".")
    oid = _git(r, "hash-object", "-w", "--stdin", stdin=b"src/a.py")
    _git(r, "update-index", "--add", "--cacheinfo", f"120000,{oid},link")
    _git(r, "update-index", "--add", "--cacheinfo", f"160000,{SUB_SHA},vendor/sub")
    _git(r, "commit", "-qm", "init")
    sha = _git(r, "rev-parse", "HEAD")
    return r, sha


def _reader(repo: tuple[Path, str], **kw: object) -> RepoReader:
    r, sha = repo
    excluded = kw.get("excluded", ())
    assert isinstance(excluded, tuple)
    return RepoReader([RepoSource("head", r / ".git", sha, excluded)])


def test_reads_objects_not_working_tree(repo: tuple[Path, str]) -> None:
    r, _ = repo
    reader = _reader(repo)
    (r / "src" / "a.py").write_text("changed in working tree\n")
    (r / "untracked.txt").write_text("not committed\n")
    got = reader.read_file("head", "src/a.py", 1, 1)
    assert isinstance(got, dict)
    assert got["lines"] == [{"n": 1, "text": "line 1"}]
    missing = reader.read_file("head", "untracked.txt")
    assert isinstance(missing, ToolError) and missing.code == "not_found"


def test_unknown_sha_refused_at_construction(repo: tuple[Path, str]) -> None:
    r, _ = repo
    with pytest.raises(RepoReadConfigError):
        RepoReader([RepoSource("head", r / ".git", "f" * 40)])
    with pytest.raises(RepoReadConfigError):
        RepoReader([RepoSource("head", r / ".git", "HEAD")])


@pytest.mark.parametrize(
    "bad",
    ["../x", "src/../src/a.py", "/etc/passwd", "C:/x", "src\\a.py", ":(top)src", "./src", "a//b"],
)
def test_path_validation_refuses(repo: tuple[Path, str], bad: str) -> None:
    assert validate_path(bad) is None
    got = _reader(repo).read_file("head", bad)
    assert isinstance(got, ToolError) and got.code == "out_of_scope"


def test_unknown_source(repo: tuple[Path, str]) -> None:
    got = _reader(repo).read_file("ref:ue", "src/a.py")
    assert isinstance(got, ToolError) and got.code == "unknown_source"


def test_excluded_prefix_is_unreadable(repo: tuple[Path, str]) -> None:
    reader = _reader(repo, excluded=("Engine/Plugins/Marketplace/",))
    got = reader.read_file("head", "Engine/Plugins/Marketplace/P/m.cpp")
    assert isinstance(got, ToolError) and got.code == "out_of_scope"
    hits = reader.grep("head", "secret")
    assert isinstance(hits, dict)
    assert [h["path"] for h in _rows(hits, "hits")] == ["Engine/core.cpp"]
    listing = reader.list("head", "Engine/Plugins")
    assert isinstance(listing, dict) and listing["entries"] == []
    assert isinstance(reader.list("head", "Engine/Plugins/Marketplace"), ToolError)


def test_symlink_submodule_and_missing(repo: tuple[Path, str]) -> None:
    reader = _reader(repo)
    link = reader.read_file("head", "link")
    assert isinstance(link, dict) and link["symlink_target"] == "src/a.py"
    assert "lines" not in link
    sub = reader.read_file("head", "vendor/sub")
    assert isinstance(sub, dict) and sub["submodule"] == f"submodule vendor/sub @ {SUB_SHA}"
    missing = reader.read_file("head", "nope.py")
    assert isinstance(missing, ToolError) and missing.code == "not_found"
    through_link = reader.read_file("head", "link/x")
    assert isinstance(through_link, ToolError) and through_link.code == "not_found"
    binary = reader.read_file("head", "bin.dat")
    assert isinstance(binary, ToolError) and binary.code == "not_text"
    tree = reader.read_file("head", "src")
    assert isinstance(tree, ToolError) and tree.code == "not_a_file"
    listing = reader.list("head")
    assert isinstance(listing, dict)
    types = {e["name"]: e["type"] for e in _rows(listing, "entries")}
    assert types["link"] == "symlink" and types["vendor"] == "dir" and types["src"] == "dir"


def test_grep_dash_pattern_is_not_an_option(repo: tuple[Path, str]) -> None:
    got = _reader(repo).grep("head", "--version", "src/*.txt")
    assert isinstance(got, dict)
    assert got["hits"] == [{"path": "src/dash.txt", "n": 2, "text": "--version here"}]


def test_grep_pathspec_magic_refused(repo: tuple[Path, str]) -> None:
    got = _reader(repo).grep("head", "x", ":(exclude)src")
    assert isinstance(got, ToolError) and got.code == "out_of_scope"
    got = _reader(repo).grep("head", "x", "../*")
    assert isinstance(got, ToolError) and got.code == "out_of_scope"


def test_paging_cursors(repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(repo)
    first = reader.read_file("head", "src/a.py")
    assert isinstance(first, dict)
    assert len(_rows(first, "lines")) == rr.READ_MAX_LINES
    assert first["next_start"] == rr.READ_MAX_LINES + 1
    rest = reader.read_file("head", "src/a.py", rr.READ_MAX_LINES + 1)
    assert isinstance(rest, dict) and "next_start" not in rest
    assert _rows(rest, "lines")[-1] == {"n": 450, "text": "line 450"}

    monkeypatch.setattr(rr, "GREP_MAX_HITS", 300)
    hits = reader.grep("head", "^line", "src/a.py")
    assert isinstance(hits, dict) and hits["total_hits"] == 450
    assert hits["next_cursor"] == 300
    tail = reader.grep("head", "^line", "src/a.py", cursor=300)
    assert isinstance(tail, dict) and "next_cursor" not in tail
    assert len(_rows(tail, "hits")) == 150


def test_received_ranges_record(repo: tuple[Path, str]) -> None:
    received = ReceivedRanges()
    r, sha = repo
    reader = RepoReader([RepoSource("head", r / ".git", sha)], received=received)
    received.record("base", "src/a.py", 10, 12)  # initial diff, removed side
    reader.read_file("head", "src/a.py", 5, 9)
    reader.read_file("head", "src/a.py", 10, 20)
    reader.grep("head", "^line 300$", "src/a.py")
    assert received.covers("head", "src/a.py", 5, 20)
    assert received.covers("head", "src/a.py", 300, 300)
    assert not received.covers("head", "src/a.py", 4, 6)
    assert not received.covers("head", "src/a.py", 299, 300)
    assert received.covers("base", "src/a.py", 11, 12)
    assert not received.covers("head", "src/a.py", 0, 1)
    assert received.paths() == [("base", "src/a.py"), ("head", "src/a.py")]
    # Refused and failed reads record nothing.
    reader.read_file("head", "../x")
    reader.read_file("head", "nope.py")
    assert received.paths() == [("base", "src/a.py"), ("head", "src/a.py")]


def test_replace_refs_are_ignored(repo: tuple[Path, str]) -> None:
    """Gate round 1 Obj 1: a refs/replace entry must not change what the pinned sha reads."""
    r, sha = repo
    (r / "src" / "a.py").write_bytes(b"REPLACED\n")
    _git(r, "commit", "-qam", "other")
    other = _git(r, "rev-parse", "HEAD")
    _git(r, "replace", sha, other)
    # Sanity: plain git does follow the replacement.
    assert _git(r, "show", f"{sha}:src/a.py").startswith("REPLACED")
    reader = _reader((r, sha))
    rows = _rows(reader.read_file("head", "src/a.py", 1, 1), "lines")
    assert rows == [{"n": 1, "text": "line 1"}]
    got = reader.grep("head", "REPLACED")
    assert isinstance(got, dict) and got["total_hits"] == 0


def test_lf_line_numbering_matches_grep(tmp_path: Path) -> None:
    """Gate round 1 Obj 2: read_file and grep agree on line numbers; LF-bearing names parse."""
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    v_oid = _git(
        r, "hash-object", "-w", "--stdin", stdin="a\vb\fc\u2028d\nneedle here\ncrlf\r\n".encode()
    )
    odd_oid = _git(r, "hash-object", "-w", "--stdin", stdin=b"x\nneedle in odd name\n")
    # The index refuses an LF in a path, but a tree object may hold one; build the tree directly.
    tree = _git(
        r,
        "mktree",
        "-z",
        stdin=f"100644 blob {v_oid}\tv.txt\x00100644 blob {odd_oid}\todd\nname.txt\x00".encode(),
    )
    sha = _git(r, "commit-tree", "-m", "init", tree)
    reader = _reader((r, sha))
    got = reader.grep("head", "needle")
    hits = _rows(got, "hits")
    assert {"path": "v.txt", "n": 2, "text": "needle here"} in hits
    assert {"path": "odd\nname.txt", "n": 2, "text": "needle in odd name"} in hits
    assert len(hits) == 2
    rows = _rows(reader.read_file("head", "v.txt"), "lines")
    assert [x["n"] for x in rows] == [1, 2, 3]
    assert rows[0]["text"] == "a\vb\fc\u2028d"
    assert rows[1]["text"] == "needle here"
    assert rows[2]["text"] == "crlf"
    vt = reader.grep("head", "b.c")  # "." is the form feed; git runs grep under LC_ALL=C
    assert _rows(vt, "hits") == [{"path": "v.txt", "n": 1, "text": "a\vb\fc\u2028d"}]


def test_split_lf_and_parse_grep_z_units() -> None:
    assert rr._split_lf(b"") == []
    assert rr._split_lf(b"a\n") == ["a"]
    assert rr._split_lf(b"a\n\n") == ["a", ""]
    assert rr._split_lf(b"a") == ["a"]
    assert rr._parse_grep_z(b"s:p\nq\x002\x00t\vx\ns:z\x001\x00y") == [
        ("s:p\nq", 2, "t\vx"),
        ("s:z", 1, "y"),
    ]
