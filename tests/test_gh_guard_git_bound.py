"""B: ``gh`` arguments bound to the clone's git state (``spirrow_mindwire.gh_write_guard``).

Thread ``T-gh-guard-args-bound-to-local-git-state``: msg-10299 (B-1 / B-2) as revised by msg-10301
(Obj-1-1..5) and msg-10303 (Obj-2-1, Obj-2-2), approved by Einstein after msg-10303. Every value
here is synthetic; the real-git tests build their own throwaway clone under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import gh_write_guard as g

SNAP = g.GitSnapshot(origin=("o", "r"), refs=frozenset({"main", "develop", "feature/x"}))
R = "-R github.com/o/r"
H = "<<'EOF'\nbody\nEOF"
PRC = "gh pr create " + R + " --head feature/x --base develop -t t --body-file - " + H
#: A synthetic stand-in for a real value (a credential in a URL); it must never come back out.
MARK = "ZZSYNTHMARKER" + "77b2"


def _key(cmd: str, snap: g.GitSnapshot = SNAP) -> str | None:
    allowed, reason = g.decide(cmd, snap)
    if allowed:
        assert reason is None
        return None
    assert reason is not None
    m = [k for k in (*g.L2_CLASSES, *g.B_CLASSES, *g.CLASSES) if f"[{k}]" in reason]
    assert len(m) == 1, (cmd, reason)
    return m[0]


# ------------------------------------------------------------- B-1: the repository (Obj-1-1)
@pytest.mark.parametrize(
    ("cmd", "want"),
    [
        # R-B1a: -R is required, on reads and on writes
        ("gh pr view 1", "gh_repo_not_origin"),
        ("gh run list", "gh_repo_not_origin"),
        ("gh pr comment 1 --body x", "gh_repo_not_origin"),
        ("gh issue create -t x --body-file - " + H, "gh_repo_not_origin"),
        # Obj-1-1: the host is written out, and it is github.com
        ("gh pr view 1 -R o/r", "gh_repo_not_origin"),
        ("gh pr comment 1 -R o/r --body x", "gh_repo_not_origin"),
        ("gh pr view 1 -R ghe.example/o/r", "gh_not_in_table"),
        ("gh pr view 1 -R GITHUB.COM/o/r", "gh_not_in_table"),
        # R-B1b: it is the origin
        ("gh pr view 1 -R github.com/other/r", "gh_repo_not_origin"),
        ("gh pr view 1 -R github.com/o/r2", "gh_repo_not_origin"),
        ("gh pr view 1 " + R + " -R github.com/x/y", "gh_repo_not_origin"),
        ("gh pr comment 1 -R github.com/x/y --body x", "gh_repo_not_origin"),
        ("gh repo view github.com/x/y", "gh_repo_not_origin"),
        ("gh repo view", "gh_repo_not_origin"),
        ("gh repo view o/r", "gh_not_in_table"),
        ("gh repo clone github.com/x/y", "gh_repo_not_origin"),
        # a URL selector names its own repository
        ("gh pr view https://github.com/x/y/pull/1 " + R, "gh_not_in_table"),
        ("gh pr comment https://github.com/x/y/pull/1 " + R + " --body x", "gh_repo_not_origin"),
        (
            "gh issue comment https://github.com/x/y/issues/1 " + R + " --body x",
            "gh_repo_not_origin",
        ),
        ("gh issue view x/y " + R, "gh_not_in_table"),
    ],
)
def test_repository_is_the_origin_written_with_its_host(cmd: str, want: str) -> None:
    assert _key(cmd) == want


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr view 1 -R github.com/O/R",
        "gh pr view 1 --repo github.com/o/R",
        "gh repo view github.com/O/r",
        "gh pr comment 1 -R github.com/O/R --body x",
        "gh issue comment 3 " + R + " --body x",
    ],
)
def test_repository_case_does_not_matter(cmd: str) -> None:
    assert _key(cmd) is None


def test_no_origin_denies_every_repository_call() -> None:
    no_origin = g.GitSnapshot(None, SNAP.refs)
    for cmd in ("gh pr view 1 " + R, "gh repo view github.com/o/r", PRC):
        assert _key(cmd, no_origin) == "gh_repo_not_origin", cmd
    assert _key("gh auth setup-git", g.NO_GIT) is None
    assert g.decide("gh pr view 1 " + R) == g.decide("gh pr view 1 " + R, g.NO_GIT)


# ----------------------------------------------------- R-B1c / R-B1e: the environment (Obj-1-2)
@pytest.mark.parametrize(
    "cmd",
    [
        "GH_REPO=x/y gh pr view 1 " + R,
        "GH_HOST=ghe.example gh pr view 1 " + R,
        "X=1 gh pr view 1 " + R,
        "export GH_REPO=x/y; gh pr view 1 " + R,
        "export GH_HOST; gh pr view 1 " + R,
        "declare -x GH_HOST=ghe.example && gh pr view 1 " + R,
        "export GIT_DIR=/elsewhere/.git; gh pr view 1 " + R,
        "GIT_DIR=/elsewhere/.git; gh pr view 1 " + R,
        "gh pr view 1 " + R + "; GH_HOST=x",
    ],
)
def test_setting_gh_or_git_variables_denies(cmd: str) -> None:
    assert _key(cmd) == "gh_repo_not_origin"


def test_other_variables_without_gh_are_untouched() -> None:
    assert g.decide("export GH_HOST=x", g.NO_GIT) == (True, None)
    assert _key("export FOO=1; gh pr view 1 " + R) is None


# ------------------------------------------------------------------- gh api (Obj-1-1, Obj-1-3)
_API = "gh api -X POST --hostname github.com -f body=x "


@pytest.mark.parametrize(
    "endpoint",
    ["repos/o/r/issues/1/comments", "/repos/o/r/issues", "repos/O/R/pulls/2/reviews"],
)
def test_api_endpoint_of_the_origin_is_allowed(endpoint: str) -> None:
    assert _key(_API + endpoint) is None


@pytest.mark.parametrize(
    "endpoint",
    [
        "repos/x/y/issues",
        "repos/o/r/../../x/y/issues",
        "repos/o/r/./issues",
        "repos/o/r/%2e%2e/%2e%2e/x/y/issues",
        "repos/o/r/issues?x=1",
        "repos/o/r/issues#x",
        "repos/o/r//issues",
        "repos/o/r/issues/",
        "repos/{owner}/{repo}/issues",
        "repos/o/r\\issues",
        "graphql",
        "user",
        "https://api.github.com/repos/o/r/issues",
        "repos/o",
    ],
)
def test_api_endpoint_outside_the_origin_is_denied(endpoint: str) -> None:
    # `?`, `{` and `}` already make the word non-literal to L-p (`other`); the endpoint rule
    # denies them on its own as well.
    assert _key(_API + endpoint) in ("gh_repo_not_origin", "other")
    assert g._api_bound(["--hostname", "github.com", endpoint], SNAP) == "gh_repo_not_origin"


@pytest.mark.parametrize(
    "cmd",
    [
        "gh api -X POST repos/o/r/issues -f title=x",
        "gh api -X POST repos/o/r/issues --hostname ghe.example -f title=x",
        "gh api -X POST repos/o/r/issues --hostname github.com --hostname x -f title=x",
    ],
)
def test_api_needs_the_github_hostname(cmd: str) -> None:
    assert _key(cmd) == "gh_repo_not_origin"


# ------------------------------------------------------------------- B-2: the branches (§2)
@pytest.mark.parametrize(
    ("cmd", "want"),
    [
        ("gh pr view feature/x " + R, None),
        ("gh pr view feature/y " + R, "gh_ref_not_local"),
        ("gh pr checkout main " + R, None),
        ("gh pr merge nope " + R + " --squash", "gh_ref_not_local"),
        ("gh ruleset check develop " + R, None),
        ("gh ruleset check nope " + R, "gh_ref_not_local"),
        # R-B1d: no selector means the current branch
        ("gh pr view " + R, "gh_ref_not_local"),
        ("gh pr merge " + R + " --squash", "gh_ref_not_local"),
        ("gh pr comment " + R + " --body x", "gh_ref_not_local"),
        ("gh ruleset check " + R, "gh_ref_not_local"),
        ("gh pr status " + R, "gh_not_in_table"),
        ("gh pr comment feature/x " + R + " --body x", None),
        ("gh pr comment nope " + R + " --body x", "gh_ref_not_local"),
    ],
)
def test_branch_arguments_exist_locally(cmd: str, want: str | None) -> None:
    assert _key(cmd) == want


# -------------------------------------------------- pr create: four arguments (Obj-2-1, Obj-2-2)
def test_pr_create_with_the_four_arguments_and_local_refs_is_allowed() -> None:
    # Allowed because gh 2.92.0 neither pushes nor reads local git for these values when all
    # four are given (module docstring, "pr create in gh 2.92.0").
    assert _key(PRC) is None
    assert _key("gh pr create " + R + " -H feature/x -B develop --title t --body b") is None


@pytest.mark.parametrize(
    ("cmd", "want"),
    [
        ("gh pr create " + R + " --head feature/x -t t --body-file - " + H, "gh_ref_not_local"),
        ("gh pr create " + R + " --base develop -t t --body-file - " + H, "gh_ref_not_local"),
        ("gh pr create " + R + " --head nope --base develop -t t --body b", "gh_ref_not_local"),
        (
            "gh pr create " + R + " --head feature/x --base nope -t t --body b",
            "gh_base_not_develop",
        ),
        ("gh pr create " + R + " --head feature/x --base develop --body-file - " + H, "other"),
        ("gh pr create " + R + " --head feature/x --base develop -t t", "other"),
        ("gh pr create " + R + " --head feature/x --base develop -t t --body b --fill", "other"),
        (
            "gh pr create " + R + " --head feature/x --base develop -t t --body b --fill-first",
            "other",
        ),
        ("gh pr create " + R + " --head feature/x --base develop -t t --body b --web", "other"),
        ("gh pr create --head feature/x --base develop -t t --body b", "gh_repo_not_origin"),
        ("cd other && " + PRC, "compound"),
        ("GIT_DIR=/elsewhere/.git " + PRC, "other"),
    ],
)
def test_pr_create_without_the_four_arguments_is_denied(cmd: str, want: str) -> None:
    assert _key(cmd) == want


# ------------------------------------------------------------- branch options (Obj-1-4)
@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr list " + R + " --base main",
        "gh pr list " + R + " --head main",
        "gh run list " + R + " --branch main",
        "gh run list " + R + " -b main",
        "gh workflow view ci.yml " + R + " --ref main",
        "gh repo clone github.com/o/r -- -b main",
    ],
)
def test_other_branch_options_stay_outside_the_table(cmd: str) -> None:
    assert _key(cmd) == "gh_not_in_table"


def test_no_value_table_takes_a_branch_option() -> None:
    tables = [g._L2_COMMON_VAL, g._L2_STATE_VAL, *g._L2_ROW_VAL.values()]
    for t in tables:
        assert not (set(t) & g._BRANCH_OPTS), t
    # `-b` is `--body` to `pr`/`issue` (a branch only to `run list`), so it is not counted there.
    assert not (g.ALLOW_PI_OPTS & (g._BRANCH_OPTS - {"-b"}))
    assert set(g.ALLOW_PR_CREATE_REF_OPTS) <= g._BRANCH_OPTS


# ---------------------------------------------------------------- snapshot purity (Obj-1-5)
def test_decide_is_a_pure_function_of_cmd_and_snapshot() -> None:
    for cmd in (PRC, "gh pr view feature/x " + R, "gh pr view 1 -R o/r"):
        first = g.decide(cmd, SNAP)
        assert all(g.decide(cmd, SNAP) == first for _ in range(5))


def test_git_needs_names_what_the_judgement_will_look_up() -> None:
    needs, names = g.git_needs(PRC)
    assert needs and {"feature/x", "develop"} <= names
    assert g.git_needs("git status") == (False, frozenset())
    assert g.git_needs("gh auth setup-git") == (True, frozenset())
    # a numeric selector is looked up too (it may be a branch name); decide reads it as a number
    assert g.git_needs("gh pr view 12 " + R)[1] == frozenset({"12"})
    assert _key("gh pr view 12 " + R, g.GitSnapshot(("o", "r"), frozenset())) is None
    assert "x" in g.git_needs("gh pr list --base=x " + R)[1]
    assert g.git_needs(None) == (False, frozenset())
    many = "gh pr view " + " ".join(f"b{i}" for i in range(20)) + " " + R
    assert len(g.git_needs(many)[1]) == g._MAX_REF_LOOKUPS


# ----------------------------------------------------------------- the origin URL (§1)
@pytest.mark.parametrize(
    ("url", "want"),
    [
        ("https://github.com/O/R.git", ("o", "r")),
        ("https://github.com/o/r", ("o", "r")),
        ("https://user:" + MARK + "@github.com/o/r.git\n", ("o", "r")),
        ("ssh://git@github.com/o/r.git", ("o", "r")),
        ("ssh://git@github.com:22/o/r", ("o", "r")),
        ("git@github.com:o/r.git", ("o", "r")),
        ("git@GitHub.com:o/r", ("o", "r")),
        ("https://ghe.example/o/r.git", None),
        ("https://github.com.evil.example/o/r", None),
        ("git@ghe.example:o/r.git", None),
        ("/local/path/r.git", None),
        ("https://github.com/o", None),
        ("", None),
    ],
)
def test_parse_origin_url(url: str, want: tuple[str, str] | None) -> None:
    assert g.parse_origin_url(url) == want


# ------------------------------------------------------- reading git, faked (C-42, fail-closed)
class _Done:
    def __init__(self, rc: int, out: bytes = b"") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = b"fatal: " + MARK.encode()


def test_snapshot_reads_origin_and_refs_by_exit_status(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], **kw: Any) -> _Done:
        calls.append(args)
        assert kw.get("capture_output") is True and "shell" not in kw
        assert not any(k.upper().startswith("GIT_") for k in kw["env"])
        if args[3:] == ["remote", "get-url", "origin"]:
            return _Done(0, ("https://u:" + MARK + "@github.com/O/R.git\n").encode())
        if args[3:] == ["show-ref", "--verify", "--quiet", "refs/remotes/origin/main"]:
            return _Done(0)
        return _Done(1)

    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    monkeypatch.setattr(subprocess, "run", run)
    snap = g.read_git_snapshot("clone", True, frozenset({"main", "feature/x", "a..b"}))
    assert snap == g.GitSnapshot(("o", "r"), frozenset({"main"}))
    assert all(c[:3] == ["git", "-C", "clone"] for c in calls)
    assert not any("a..b" in " ".join(c) for c in calls)
    assert MARK not in repr(snap)
    # only refs/remotes/origin/main exists: a remote-tracking ref counts, a missing one does not
    assert _key("gh pr view main " + R, snap) is None
    assert _key("gh pr view feature/x " + R, snap) == "gh_ref_not_local"
    # and with no develop at all, pr create stops on D1 instead of falling back to main
    assert _key(PRC, snap) == "gh_develop_missing"


@pytest.mark.parametrize(
    "exc", [subprocess.TimeoutExpired(["git"], 2.0), OSError("no git " + MARK), ValueError()]
)
def test_git_failure_leaves_the_snapshot_empty(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def run(*_a: Any, **_k: Any) -> Any:
        raise exc

    monkeypatch.setattr(subprocess, "run", run)
    snap = g.read_git_snapshot("clone", True, frozenset({"main"}))
    assert snap == g.NO_GIT
    assert _key("gh pr view 1 " + R, snap) == "gh_repo_not_origin"


def test_snapshot_without_a_cwd_is_empty() -> None:
    assert g.read_git_snapshot(None, True, frozenset({"main"})) == g.NO_GIT
    assert g.read_git_snapshot("", True, frozenset()) == g.NO_GIT


def test_hook_output_carries_nothing_git_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: Any
) -> None:
    def run(args: list[str], **_k: Any) -> _Done:
        if args[3:5] == ["remote", "get-url"]:
            return _Done(0, ("https://u:" + MARK + "@github.com/x/y.git").encode())
        return _Done(128)

    monkeypatch.setattr(subprocess, "run", run)
    caplog.set_level(logging.DEBUG)
    data = {
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr view feature/x " + R},
        "cwd": "clone",
    }
    out = asyncio.run(g.gh_write_pretooluse(data, None, {"signal": None}))  # type: ignore[arg-type]
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]  # type: ignore[typeddict-item]
    assert reason == g.deny_text("gh_repo_not_origin", g.FAMILY_UNKNOWN)
    assert MARK not in str(out)
    captured = capsys.readouterr()
    assert MARK not in captured.out + captured.err
    assert MARK not in caplog.text


@pytest.mark.parametrize("key", [k for k in g.B_CLASSES if k not in g.D1_CLASSES])
def test_b_texts_are_fixed_and_carry_the_placeholder_request(key: str) -> None:
    text = g.deny_text(key, g.FAMILY_PR_ISSUE)
    assert text == g.deny_text(key, g.FAMILY_API)
    assert text.startswith(f"L-p denied this gh call [{key}]: ")
    assert "replaced by a placeholder" in text


def test_p1_tells_the_host_form_and_local_branches() -> None:
    assert "-R github.com/owner/repo" in g.P1_PROMPT_BLOCK
    assert "--hostname github.com" in g.P1_PROMPT_BLOCK
    assert "Use only branches that exist in this clone" in g.P1_PROMPT_BLOCK
    assert "`gh pr status" not in g.P1_PROMPT_BLOCK


# ------------------------------------------------------------- the hook against a real clone
_GIT = shutil.which("git")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.mark.skipif(_GIT is None, reason="git is not installed")
def test_hook_reads_the_clone_at_its_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "-q", "-b", "main")
    _git(clone, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
         "--allow-empty", "-m", "init")  # fmt: skip
    _git(clone, "branch", "feature/x")
    _git(clone, "branch", "develop")
    _git(clone, "remote", "add", "origin", "https://github.com/o/r.git")
    other = tmp_path / "other"
    other.mkdir()
    # the hook's own GIT_* must not redirect what it reads
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    def hook(cmd: str, cwd: Path) -> Any:
        data = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(cwd)}
        return asyncio.run(g.gh_write_pretooluse(data, None, {"signal": None}))  # type: ignore[arg-type]

    assert hook("gh pr view feature/x " + R, clone) == {}
    assert hook("gh pr create " + R + " --head feature/x --base develop -t t --body b", clone) == {}
    assert hook("gh pr create " + R + " --head feature/x --base main -t t --body b", clone) != {}
    assert hook("gh pr view feature/y " + R, clone) != {}
    assert hook("gh pr view 1 -R github.com/x/y", clone) != {}
    assert hook("gh pr view 1 " + R, other) != {}  # not a git clone


def test_git_needs_keeps_numeric_branch_candidates() -> None:
    needs, names = g.git_needs("gh pr create " + R + " --head 123 --base 456 -t t --body b")
    assert needs and {"123", "456"} <= names
    _, names = g.git_needs("gh pr create " + R + " --head=123 --base=456 -t t --body b")
    assert {"123", "456"} <= names


@pytest.mark.skipif(_GIT is None, reason="git is not installed")
def test_hook_accepts_numeric_branches(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "-q", "-b", "main")
    _git(clone, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
         "--allow-empty", "-m", "init")  # fmt: skip
    _git(clone, "branch", "123")
    _git(clone, "branch", "456")
    _git(clone, "branch", "develop")
    _git(clone, "remote", "add", "origin", "https://github.com/o/r.git")

    def hook(cmd: str) -> Any:
        data = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(clone)}
        return asyncio.run(g.gh_write_pretooluse(data, None, {"signal": None}))  # type: ignore[arg-type]

    assert hook("gh pr create " + R + " --head 123 --base develop -t t --body b") == {}
    assert hook("gh pr create " + R + " --head=123 --base=develop -t t --body b") == {}
    assert hook("gh pr create " + R + " --head 789 --base develop -t t --body b") != {}
    # a numeric base is looked up like any branch, and then refused by D1 (base is not develop)
    assert hook("gh pr create " + R + " --head 123 --base 456 -t t --body b") != {}
    assert hook("gh pr create " + R + " --head main --base 789 -t t --body b") != {}
    assert hook("gh pr view 1 " + R) == {}
