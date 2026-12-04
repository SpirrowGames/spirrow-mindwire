"""Widened hunk generator (design v3.1 §2, v3.2, v3.9 D-A'), checked with real git.

AC-3: files the generator does not touch match GitHub's diff byte for byte.
AC-4: the widened diff applies to the base tree with ``git apply --unidiff-zero`` and reproduces
every head blob byte for byte, including a file without a final newline.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from spirrow_mindwire.naysayer.gate_input.hunks import (
    GateInputCorrespondenceError,
    HeadFile,
    build_widened_diff,
    git_blob_sha,
    parse_diff,
)
from spirrow_mindwire.naysayer.gate_input.syntax_client import (
    Anchor,
    FileStatus,
    FileUnits,
    UnitRange,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")


def _repo(tmp_path: Path, base: dict[str, str], head: dict[str, str | None]) -> tuple[Path, str]:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    for p, c in base.items():
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_bytes(c.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    for p, hc in head.items():
        if hc is None:
            (repo / p).unlink()
        else:
            (repo / p).parent.mkdir(parents=True, exist_ok=True)
            (repo / p).write_bytes(hc.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    return repo, _git(repo, "diff", "-U3", "HEAD~1", "HEAD")


def _heads(head: dict[str, str | None]) -> dict[str, HeadFile]:
    return {
        p: HeadFile(c.encode(), git_blob_sha(c.encode())) for p, c in head.items() if c is not None
    }


def _apply_and_check(repo: Path, widened: str, head: dict[str, str | None]) -> None:
    _git(repo, "checkout", "-q", "HEAD~1")
    patch = repo.parent / "w.patch"
    patch.write_bytes(widened.encode())
    _git(repo, "apply", "--unidiff-zero", str(patch))
    for p, c in head.items():
        if c is None:
            assert not (repo / p).exists()
        else:
            assert (repo / p).read_bytes() == c.encode(), p


PY_BASE = "".join(
    [
        "import os\n",
        "\n",
        "\n",
        "class A:\n",
        "    def f(self):\n",
        "        x = 1\n",
        "        if x:\n",
        "            return 1\n",
        "        return 2\n",
        "\n",
        "    def g(self):\n",
        "        return 3\n",
        "\n",
        "\n",
        "def top():\n",
        "    pass\n",
        "\n",
        "\n",
        "def last():\n",
        "    return 9\n",
    ]
)


def test_units_context_only_and_whole_fallback(tmp_path: Path) -> None:
    head_py = PY_BASE.replace("        x = 1\n", "        x = 2\n").replace(
        "def top():\n    pass\n\n\n", ""
    )
    base = {"a.py": PY_BASE, "doc.md": "t\n\npara one\nline\n\nend"}
    head: dict[str, str | None] = {"a.py": head_py, "doc.md": "t\n\npara ONE\nline\n\nend"}
    repo, raw = _repo(tmp_path, base, head)
    fds = {fd.path: fd for fd in parse_diff(raw)}
    anchors = [r.anchor for r in fds["a.py"].regions]
    assert anchors[0] == Anchor(6, 6)
    assert anchors[1].gap_after is not None
    # S: method f (lines 5-9, heading the class chain); the deletion between top-level
    # statements gets no range (D-A' / v3.2: no required context).
    answers = {
        "a.py": FileUnits("a.py", FileStatus.OK, (UnitRange(5, 9, "class A:"),)),
        "doc.md": FileUnits("doc.md", FileStatus.UNPARSED, reason="http-503"),
    }
    w = build_widened_diff(raw, _heads(head), answers)
    text = w.text
    assert "@@ -5,5 +5,5 @@ class A:" in text
    assert "         if x:\n             return 1\n         return 2\n" in text
    assert "def g" not in text  # nothing outside S: no 3-line context, no class fallback
    assert re.search(r"^@@ -\d+,4 \+\d+,0 @@", text, re.M)  # deletion, no context
    modes = {f.path: (f.mode, f.reason) for f in w.files}
    assert modes == {"a.py": ("units", ""), "doc.md": ("whole", "http-503")}
    assert "@@ -1,6 +1,6 @@" in text  # whole file, incl. no-EOL tail
    assert text.count("\\ No newline at end of file") == 1  # after the unchanged last line
    _apply_and_check(repo, text, head)


def test_service_unreachable_sends_every_file_whole(tmp_path: Path) -> None:
    head: dict[str, str | None] = {"a.py": PY_BASE.replace("return 3", "return 4")}
    repo, raw = _repo(tmp_path, {"a.py": PY_BASE}, head)
    w = build_widened_diff(raw, _heads(head), None)
    assert [f.reason for f in w.files] == ["service-unavailable"]
    assert "@@ -1,20 +1,20 @@" in w.text
    _apply_and_check(repo, w.text, head)


def test_adjacent_deletions_eof_deletion_and_new_file(tmp_path: Path) -> None:
    base = {
        "m.py": "def a():\n    pass\n\n\ndef b():\n    pass\n\n\ndef c():\n    pass\n",
        "gone.py": "z = 0\n",
    }
    head: dict[str, str | None] = {
        "m.py": "def a():\n    pass\n",
        "n.py": "x = 1\ny = 2\n",
        "gone.py": None,
    }
    repo, raw = _repo(tmp_path, base, head)
    answers = {
        "m.py": FileUnits("m.py", FileStatus.OK, ()),
        "n.py": FileUnits("n.py", FileStatus.OK, (UnitRange(1, 2),)),
    }
    w = build_widened_diff(raw, _heads(head), answers)
    assert "@@ -3,8 +2,0 @@" in w.text
    _apply_and_check(repo, w.text, head)


def test_passthrough_files_match_github_byte_for_byte(tmp_path: Path) -> None:
    base = {"gone.py": "x = 1\n", "bin.dat": "\x00\x01\x02", "keep.py": "a = 1\n"}
    head: dict[str, str | None] = {"gone.py": None, "bin.dat": "\x00\x01\x03", "keep.py": "a = 2\n"}
    _, raw = _repo(tmp_path, base, head)
    w = build_widened_diff(raw, _heads(head), {})
    for fd in parse_diff(raw):
        if fd.path in (None, "bin.dat"):
            assert "\n".join(fd.text()) in w.text
    modes = sorted(f.mode for f in w.files)
    assert modes == ["passthrough", "passthrough", "whole"]
    # Not applied here: a "Binary files differ" section has no patch data in any diff.


def test_hunk_row_that_looks_like_a_header_is_kept(tmp_path: Path) -> None:
    base = {"n.md": "a\n-- option\nb\n"}
    head: dict[str, str | None] = {"n.md": "a\n++ option\nb\n"}
    repo, raw = _repo(tmp_path, base, head)
    (fd,) = parse_diff(raw)
    assert fd.regions[0].raw == ["--- option", "+++ option"]
    w = build_widened_diff(raw, _heads(head), {"n.md": FileUnits("n.md", FileStatus.OK, ())})
    _apply_and_check(repo, w.text, head)


def test_blob_sha_mismatch_fails(tmp_path: Path) -> None:
    head: dict[str, str | None] = {"a.py": "a = 2\n"}
    _, raw = _repo(tmp_path, {"a.py": "a = 1\n"}, head)
    with pytest.raises(GateInputCorrespondenceError):
        build_widened_diff(raw, {"a.py": HeadFile(b"a = 2\n", "0" * 40)}, None)


def test_content_that_disagrees_with_the_diff_fails(tmp_path: Path) -> None:
    head: dict[str, str | None] = {"a.py": "a = 2\n"}
    _, raw = _repo(tmp_path, {"a.py": "a = 1\n"}, head)
    other = b"a = 3\n"
    with pytest.raises(GateInputCorrespondenceError):
        build_widened_diff(raw, {"a.py": HeadFile(other, git_blob_sha(other))}, None)


def test_g1_branch_body_is_inside_the_hunk(tmp_path: Path) -> None:
    # The msg-2442 shape: the change sits 3 lines above an `if` whose body U=3 would cut off.
    base_src = (
        "def run(prs):\n"
        "    pairs = []\n"
        "    for pr in prs:\n"
        "        status = 1\n"
        "        x = 0\n"
        "        y = 0\n"
        "        if pr.closed:\n"
        "            # comment\n"
        "            pairs.append(pr)\n"
        "            continue\n"
        "    return pairs\n"
    )
    head_src = base_src.replace("status = 1", "status = 2")
    head: dict[str, str | None] = {"p.py": head_src}
    repo, raw = _repo(tmp_path, {"p.py": base_src}, head)
    assert "pairs.append(pr)" not in raw  # the defect at U=3
    w = build_widened_diff(
        raw, _heads(head), {"p.py": FileUnits("p.py", FileStatus.OK, (UnitRange(1, 11),))}
    )
    assert "            pairs.append(pr)" in w.text
    _apply_and_check(repo, w.text, head)


# Paths Git quotes in ---/+++ headers (C-style escapes, octal for non-ASCII under the default
# core.quotePath) and a path with a space (unquoted, trailing tab). Built in the index only, so
# names no Windows filesystem accepts (tab, quote, backslash) are exercised on every host.
ODD_PATHS = ["a\tb.py", "日本語.py", 'q"uote.py', "back\\slash.py", "sp ace.py", "plain.py"]


def _index_commit(repo: Path, files: dict[str, str], parent: str | None) -> str:
    _git(repo, "read-tree", "--empty")
    for p, c in files.items():
        sha = (
            subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=repo,
                input=c.encode(),
                check=True,
                capture_output=True,
            )
            .stdout.decode()
            .strip()
        )
        _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{sha},{p}")
    tree = _git(repo, "write-tree").strip()
    args = ["commit-tree", tree, "-m", "c"] + (["-p", parent] if parent else [])
    return _git(repo, *args).strip()


def _index_blobs(repo: Path) -> dict[str, str]:
    out = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=repo, check=True, capture_output=True
    ).stdout.decode("utf-8")
    blobs = {}
    for entry in filter(None, out.split("\0")):
        meta, path = entry.split("\t", 1)
        blobs[path] = meta.split()[1]
    return blobs


class _RepoBlobs:
    def __init__(self, repo: Path, head: str) -> None:
        self.repo, self.head = repo, head

    async def fetch_compare_blob_shas(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> dict[str, str]:
        _git(self.repo, "read-tree", self.head)
        return _index_blobs(self.repo)

    async def fetch_blob_bytes(self, owner: str, repo: str, sha: str) -> bytes:
        return subprocess.run(
            ["git", "cat-file", "blob", sha], cwd=self.repo, check=True, capture_output=True
        ).stdout


@pytest.mark.anyio
async def test_quoted_and_non_ascii_paths_resolve(tmp_path: Path) -> None:
    from spirrow_mindwire.naysayer.gate_input.build import build_widened_input

    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.protectNTFS", "false")  # index-only names; nothing is checked out
    base_files = dict.fromkeys(ODD_PATHS, "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\n")
    head_files = {p: c.replace("d = 4", "d = 40") for p, c in base_files.items()}
    base = _index_commit(repo, base_files, None)
    head = _index_commit(repo, head_files, base)
    raw = _git(repo, "diff", "-U3", base, head)
    assert '+++ "b/a\\tb.py"' in raw and '"b/\\346\\227\\245' in raw  # git really quotes them
    assert "+++ b/sp ace.py\t" in raw

    assert sorted(str(fd.path) for fd in parse_diff(raw)) == sorted(ODD_PATHS)

    widened = await build_widened_input(
        _RepoBlobs(repo, head),
        None,
        owner="o",
        repo="r",
        base_ref=base,
        head_sha=head,
        raw_diff=raw,
    )
    assert sorted(f.path for f in widened.files) == sorted(ODD_PATHS)
    assert {f.mode for f in widened.files} == {"whole"}

    # Units path too: answers are keyed by the decoded name.
    answers = {p: FileUnits(p, FileStatus.OK, (UnitRange(3, 5),)) for p in ODD_PATHS}
    heads = {p: HeadFile(c.encode(), git_blob_sha(c.encode())) for p, c in head_files.items()}
    units = build_widened_diff(raw, heads, answers)
    assert {f.mode for f in units.files} == {"units"}

    # Reconstruction: both diffs apply to the base index and reproduce every head blob.
    for text in (widened.text, units.text):
        _git(repo, "read-tree", base)
        patch = tmp_path / "w.patch"
        patch.write_bytes(text.encode())
        _git(repo, "apply", "--cached", "--unidiff-zero", str(patch))
        assert _index_blobs(repo) == {p: git_blob_sha(c.encode()) for p, c in head_files.items()}


def test_header_path_decoding() -> None:
    from spirrow_mindwire.naysayer.gate_input.hunks import header_path

    assert header_path("b/plain.py") == "b/plain.py"
    assert header_path("/dev/null") == "/dev/null"
    assert header_path("b/sp ace.py\t") == "b/sp ace.py"
    assert header_path('"b/a\\tb\\"c\\\\d.py"') == 'b/a\tb"c\\d.py'
    assert header_path('"b/\\346\\227\\245.py"') == "b/日.py"
    with pytest.raises(ValueError):
        header_path('"b/unterminated')
