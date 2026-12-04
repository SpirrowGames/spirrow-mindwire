"""wip_gc (T-unified-stop-watchdog msg-10652): criteria A-C, keep rules, actions, modes."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import wip_gc
from spirrow_mindwire.clone_guard import GitResult
from spirrow_mindwire.wip_gc import WipGc

PROJECT = "proj"
SLUG = "o/r"
THREAD = "T-some-thread"
STAMP = "20261101T000000Z"
LATER = datetime.now(UTC) + timedelta(days=45)


def _git_proc(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git with a fixed identity and config, so the host's global config (identity,
    autocrlf, gpg signing, merge editor) cannot change what a test sees."""
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
        GIT_TERMINAL_PROMPT="0",
        GIT_EDITOR="true",
        GIT_MERGE_AUTOEDIT="no",
    )
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _git(repo: Path, *args: str) -> str:
    proc = _git_proc(repo, *args)
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} -> exit {proc.returncode}\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc.stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "proj-impl"
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True)
    _git(repo, "switch", "-q", "-c", "main")
    _commit(repo, "base.txt", "base\n")
    _git(repo, "push", "-q", "origin", "main")
    # The cleaner never fetches; a GitHub-looking URL gives it a slug for the PR listing.
    _git(repo, "remote", "set-url", "origin", f"https://github.com/{SLUG}.git")
    return repo


@pytest.fixture()
def state(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    _cache(d, {})
    return d


def _cache(state: Path, threads: dict[str, str]) -> None:
    data = {PROJECT: {t: {"key": f"{status}|msg-1"} for t, status in threads.items()}}
    (state / wip_gc.CACHE_NAME).write_text(json.dumps(data), encoding="utf-8")


def _wip(clone: Path, name: str, file: str = "wip.txt") -> str:
    """A ``wip/<name>`` branch one commit ahead of main; the clone stays on main."""
    _git(clone, "switch", "-q", "-c", f"wip/{name}")
    sha = _commit(clone, file, f"{name}\n")
    _git(clone, "switch", "-q", "main")
    return sha


def _prs(heads: list[tuple[str, str]] | None) -> Any:
    calls: list[str] = []

    def lister(slug: str, _timeout: float) -> list[tuple[str, str]] | None:
        calls.append(slug)
        return heads

    lister.calls = calls  # type: ignore[attr-defined]
    return lister


def _gc(
    clone: Path,
    state: Path,
    *,
    mode: str = "on",
    now: datetime | None = None,
    heads: list[tuple[str, str]] | None = None,
    git: Any = None,
) -> WipGc:
    kw: dict[str, Any] = {}
    if git is not None:
        kw["git"] = git
    return WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode=mode,
        list_prs=_prs([] if heads is None else heads),
        now=lambda: now or datetime.now(UTC),
        **kw,
    )


def _ref_exists(clone: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "-q", "--verify", ref],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _decision(gc: WipGc, ref_suffix: str) -> wip_gc.Decision:
    return next(d for d in gc.decisions if d.ref.endswith(ref_suffix))


def _log(state: Path) -> list[dict[str, Any]]:
    path = state / wip_gc.LOG_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# -- names and modes -----


def test_mode_from_env() -> None:
    assert wip_gc.mode_from_env({}) == "shadow"
    assert wip_gc.mode_from_env({"MINDWIRE_WIP_GC": "bogus"}) == "shadow"
    assert wip_gc.mode_from_env({"MINDWIRE_WIP_GC": " ON "}) == "on"
    assert wip_gc.mode_from_env({"MINDWIRE_WIP_GC": "off"}) == "off"


def test_name_facts() -> None:
    assert wip_gc.wip_name_facts(f"{THREAD}-{STAMP}") == (
        THREAD,
        datetime(2026, 11, 1, tzinfo=UTC),
    )
    assert wip_gc.wip_name_facts(f"feature/{THREAD}-{STAMP}")[0] == THREAD
    assert wip_gc.wip_name_facts(f"detached-abcdef12-{STAMP}")[0] is None
    assert wip_gc.wip_name_facts("no-stamp") == (None, None)
    thread, at = wip_gc.rescue_name_facts(f"{THREAD}/{STAMP}-6bdd353b/01")
    assert thread == THREAD and at == datetime(2026, 11, 1, tzinfo=UTC)
    assert wip_gc.stash_thread(f"On main: wip for {THREAD}, later") == THREAD
    assert wip_gc.stash_thread("On main: nothing") is None


# -- criteria -----


def test_a_patch_equivalent_still_bundles_before_delete(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-x-{STAMP}", file="same.txt")
    # The same patch lands on main as a different commit (another message).
    (clone / "same.txt").write_text(f"T-x-{STAMP}\n", encoding="utf-8")
    _git(clone, "add", "same.txt")
    _git(clone, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "same change, landed")
    _git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    gc = _gc(clone, state)
    summary = gc.run()
    d = _decision(gc, f"T-x-{STAMP}")
    assert d.criteria == ["A"] and d.action == "deleted", d.reason
    assert d.export is not None and Path(d.export).is_file()  # gate objection 1: always export
    assert _git(clone, "bundle", "list-heads", d.export).split()[0] == sha
    assert not _ref_exists(clone, f"refs/heads/wip/T-x-{STAMP}")
    assert summary["deleted"] == 1


def test_a_tip_reachable_from_main_needs_no_export(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-x-{STAMP}")
    _git(clone, "update-ref", "refs/remotes/origin/main", sha)
    gc = _gc(clone, state)
    gc.run()
    d = _decision(gc, f"T-x-{STAMP}")
    assert d.criteria == ["A"] and d.action == "deleted" and d.export is None


def test_a_is_false_for_a_merge_with_its_own_edits(clone: Path, state: Path) -> None:
    """Gate objection 1: both parents are in main, the merge's conflict-resolution edit is not.
    git cherry ignores merges, so A must not hold, and the branch is kept."""
    base = _git(clone, "rev-parse", "main")
    _git(clone, "switch", "-q", "-c", "side")
    (clone / "base.txt").write_text("side\n", encoding="utf-8")
    _git(clone, "-c", "commit.gpgsign=false", "commit", "-q", "-am", "side edit")
    _git(clone, "switch", "-q", "main")
    (clone / "base.txt").write_text("main\n", encoding="utf-8")
    _git(clone, "-c", "commit.gpgsign=false", "commit", "-q", "-am", "main edit")
    main_before = _git(clone, "rev-parse", "main")
    _git(clone, "switch", "-q", "-c", f"wip/T-m-{STAMP}")
    # The merge runs with the same fixed identity as every other call. Without one (CI has no
    # global identity) git refuses before it starts, leaving no MERGE_HEAD for the commit below.
    proc = _git_proc(clone, "merge", "--no-commit", "--no-ff", "side")
    assert proc.returncode == 1 and "CONFLICT" in proc.stdout + proc.stderr, proc
    assert _git_proc(clone, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0
    (clone / "base.txt").write_text("resolved by hand, only here\n", encoding="utf-8")
    _git(clone, "add", "base.txt")
    _git(clone, "commit", "-q", "-m", "merge side, resolved by hand")
    assert len(_git(clone, "rev-parse", "HEAD^@").split()) == 2  # a real two-parent merge
    _git(clone, "switch", "-q", "main")
    # origin/main holds both parents (main and side), but not the resolution.
    _git(clone, "merge", "-q", "-s", "ours", "--no-edit", "side")
    _git(clone, "update-ref", "refs/remotes/origin/main", "main")
    assert base != main_before
    cherry = _git(clone, "cherry", "main", f"wip/T-m-{STAMP}")
    assert "+" not in cherry  # what made the old A unsafe
    gc = _gc(clone, state)
    gc.run()
    d = _decision(gc, f"T-m-{STAMP}")
    assert "A" not in d.criteria and d.action == "kept"
    assert _ref_exists(clone, f"refs/heads/wip/T-m-{STAMP}")


def test_a_is_false_without_origin_main(clone: Path, state: Path) -> None:
    _wip(clone, f"T-x-{STAMP}", file="same.txt")
    _commit(clone, "same.txt", f"T-x-{STAMP}\n")
    _git(clone, "update-ref", "-d", "refs/remotes/origin/main")
    gc = _gc(clone, state)
    gc.run()
    d = _decision(gc, f"T-x-{STAMP}")
    assert d.criteria == [] and d.action == "kept"


def test_b_resolved_thread_without_open_pr(clone: Path, state: Path) -> None:
    _cache(state, {THREAD: "resolved"})
    _wip(clone, f"{THREAD}-{STAMP}")
    gc = _gc(clone, state)
    gc.run()
    d = _decision(gc, f"{THREAD}-{STAMP}")
    assert d.criteria == ["B"] and d.action == "deleted" and d.export
    assert Path(d.export).is_file()


def test_b_false_when_an_open_pr_head_names_the_thread(clone: Path, state: Path) -> None:
    _cache(state, {THREAD: "resolved"})
    _wip(clone, f"{THREAD}-{STAMP}")
    gc = _gc(clone, state, heads=[(f"feature/{THREAD}", "0" * 40)])
    gc.run()
    d = _decision(gc, f"{THREAD}-{STAMP}")
    assert d.criteria == [] and d.action == "kept"


def test_b_false_for_an_active_or_unknown_thread(clone: Path, state: Path) -> None:
    _cache(state, {THREAD: "active"})
    _wip(clone, f"{THREAD}-{STAMP}")
    _wip(clone, f"T-not-in-cache-{STAMP}", file="other.txt")
    gc = _gc(clone, state)
    gc.run()
    assert _decision(gc, f"{THREAD}-{STAMP}").action == "kept"
    assert _decision(gc, f"T-not-in-cache-{STAMP}").action == "kept"


def test_unreadable_cache_is_fail_closed(clone: Path, state: Path) -> None:
    (state / wip_gc.CACHE_NAME).write_text("{not json", encoding="utf-8")
    _wip(clone, f"{THREAD}-{STAMP}")
    gc = _gc(clone, state)
    summary = gc.run()
    assert _decision(gc, f"{THREAD}-{STAMP}").action == "kept"
    assert summary["cache_error"] and summary["deleted"] == 0


def test_b_takes_the_thread_from_the_retreat_row(clone: Path, state: Path) -> None:
    full = "T-run-budget-exhausted-by-chain-dispatches-new-turn"
    _cache(state, {full: "resolved"})
    name = f"feature/T-run-budget-exhausted-by-chain-{STAMP}"
    sha = _wip(clone, name)
    row = {
        "kind": "retreat",
        "thread_id": full,
        "repo_dir": str(clone),
        "preserved_ref": f"wip/{name}",
        "preserved_sha": sha,
    }
    (state / wip_gc.RETREATS_NAME).write_text(json.dumps(row) + "\n", encoding="utf-8")
    gc = _gc(clone, state, mode="shadow")
    gc.run()
    d = _decision(gc, name)
    assert d.thread_id == full and d.criteria == ["B"] and d.action == "would_delete"


def test_c_idle_bundles_then_deletes_and_the_bundle_restores(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    gc = _gc(clone, state, now=LATER)
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.criteria == ["C"] and d.action == "deleted"
    assert d.export is not None
    export = Path(d.export)
    assert export.name == f"wip-T-old-{STAMP}-{sha}.bundle"
    assert export.parent == state / "wip-exports" / wip_gc.clone_id(PROJECT, clone)
    assert not _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}")
    assert _git(clone, "for-each-ref", "refs/wip-gc/") == ""  # temporary ref removed
    heads = _git(clone, "bundle", "list-heads", str(export)).split()
    _git(clone, "fetch", "-q", str(export), f"{heads[1]}:refs/heads/wip/T-old-{STAMP}")
    assert _git(clone, "rev-parse", f"refs/heads/wip/T-old-{STAMP}") == sha


def test_c_not_yet_idle(clone: Path, state: Path) -> None:
    _wip(clone, f"T-new-{STAMP}")
    gc = _gc(clone, state, now=datetime.now(UTC) + timedelta(days=29))
    gc.run()
    assert _decision(gc, f"T-new-{STAMP}").criteria == []


# -- keep rules -----


def test_checked_out_branch_is_kept(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    _git(clone, "switch", "-q", f"wip/T-old-{STAMP}")
    gc = _gc(clone, state, now=LATER)
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "kept" and d.reason == "checked out"
    assert _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}")


def test_branch_checked_out_in_another_worktree_is_kept(
    clone: Path, state: Path, tmp_path: Path
) -> None:
    _wip(clone, f"T-old-{STAMP}")
    _git(clone, "worktree", "add", "-q", str(tmp_path / "wt"), f"wip/T-old-{STAMP}")
    gc = _gc(clone, state, now=LATER)
    gc.run()
    assert _decision(gc, f"T-old-{STAMP}").reason == "checked out"


def test_open_pr_head_sha_is_kept(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    gc = _gc(clone, state, now=LATER, heads=[("feature/other", sha)])
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "kept" and d.reason == "sha is an open PR head"


def test_failed_pr_listing_keeps_every_ref(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    gc = WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode="on",
        list_prs=lambda _slug, _t: None,
        now=lambda: LATER,
    )
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "kept" and "fail closed" in d.reason


# -- actions -----


class _Spy:
    """A git runner that runs real git but can fail or interfere with chosen calls."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []
        self.fail_prefix: list[str] | None = None
        self.before: dict[str, Any] = {}

    def __call__(self, repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        argv = list(args)
        self.calls.append(argv)
        key = " ".join(argv[:2])
        hook = self.before.pop(key, None)
        if hook is not None:
            hook(repo)
        if self.fail_prefix is not None and argv[: len(self.fail_prefix)] == self.fail_prefix:
            return GitResult(1, "", "injected failure")
        self.timeouts.append(timeout)
        return wip_gc._subprocess_git(repo, argv, timeout)


def test_bundle_failure_keeps_the_branch(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    spy = _Spy()
    spy.fail_prefix = ["bundle", "verify"]
    gc = _gc(clone, state, now=LATER, git=spy)
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "error" and "verify" in d.reason
    assert _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}")
    assert _git(clone, "for-each-ref", "refs/wip-gc/") == ""
    assert not any(
        c[:2] == ["update-ref", "-d"] and c[2].startswith("refs/heads/") for c in spy.calls
    )


def test_delete_uses_the_expected_sha_and_spares_a_moved_ref(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    ref = f"refs/heads/wip/T-old-{STAMP}"
    spy = _Spy()
    moved: dict[str, str] = {}

    def move(repo: Path) -> None:
        moved["sha"] = _git(repo, "rev-parse", "main")
        _git(repo, "update-ref", ref, moved["sha"])

    # The first `update-ref -d` removes the temporary export ref and arms the hook; the second is
    # the branch delete, and the hook moves the branch right before it runs.
    spy.before["update-ref -d"] = lambda _repo: spy.before.__setitem__("update-ref -d", move)
    gc = _gc(clone, state, now=LATER, git=spy)
    gc.run()
    delete = [c for c in spy.calls if c[:3] == ["update-ref", "-d", ref]]
    assert delete == [["update-ref", "-d", ref, sha]]
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "error" and "moved" in d.reason
    assert _git(clone, "rev-parse", ref) == moved["sha"]


def _stash(clone: Path, text: str) -> str:
    (clone / "base.txt").write_text(text, encoding="utf-8")
    _git(clone, "stash", "push", "-q", "-m", text)
    return _git(clone, "rev-parse", "stash@{0}")


def test_stashes_drop_from_the_highest_index(clone: Path, state: Path) -> None:
    shas = [_stash(clone, f"edit {i}") for i in range(3)]
    spy = _Spy()
    gc = _gc(clone, state, now=LATER, git=spy)
    summary = gc.run()
    drops = [c[-1] for c in spy.calls if c[:2] == ["stash", "drop"]]
    assert drops == ["stash@{2}", "stash@{1}", "stash@{0}"]
    assert _git(clone, "stash", "list") == ""
    assert summary["deleted"] == 3
    export_dir = state / "wip-exports" / wip_gc.clone_id(PROJECT, clone)
    exports = sorted(p.name for p in export_dir.iterdir())
    assert exports == sorted(f"stash-{s}.bundle" for s in shas)


def test_stash_sha_mismatch_stops_the_clone(clone: Path, state: Path) -> None:
    _stash(clone, "edit 0")
    _stash(clone, "edit 1")
    spy = _Spy()
    spy.before["rev-parse -q"] = lambda repo: _stash(repo, "edit 2")  # shifts every index
    gc = _gc(clone, state, now=LATER, git=spy)
    gc.run()
    assert not [c for c in spy.calls if c[:2] == ["stash", "drop"]]
    assert len(_git(clone, "stash", "list").splitlines()) == 3
    stash = {d.ref: d for d in gc.decisions if d.kind == "stash"}
    assert stash["stash@{1}"].action == "error" and "moved" in stash["stash@{1}"].reason
    # The entry after the stop is not walked: one count row, not a row of its own.
    assert "stash@{0}" not in stash and gc.not_reached == 1
    counts = [r for r in _log(state) if r["action"] == "not_reached"]
    assert [r["reason"] for r in counts] == ["not_reached: 1 stash entries to drop (clone stopped)"]


def test_stash_b_needs_a_thread_token(clone: Path, state: Path) -> None:
    _cache(state, {THREAD: "resolved"})
    _stash(clone, f"wip for {THREAD}")
    _stash(clone, "no token")
    gc = _gc(clone, state, mode="shadow")
    gc.run()
    stash = {d.ref: d for d in gc.decisions if d.kind == "stash"}
    assert stash["stash@{1}"].criteria == ["B"] and stash["stash@{1}"].action == "would_delete"
    assert stash["stash@{0}"].criteria == []


def _patch(state: Path, thread: str = THREAD, stamp: str = STAMP) -> tuple[Path, Path]:
    stem = f"proj-impl-discarded-{thread}-{stamp}"
    patch, listed = state / f"{stem}.patch", state / f"{stem}.untracked.txt"
    patch.write_text("diff\n", encoding="utf-8")
    listed.write_text("# none\n", encoding="utf-8")
    return patch, listed


def test_patch_deleted_when_c_holds(clone: Path, state: Path) -> None:
    patch, listed = _patch(state)
    gc = _gc(clone, state, now=LATER)
    gc.run()
    d = _decision(gc, patch.name)
    assert d.criteria == ["C"] and d.action == "deleted" and d.export is None
    assert not patch.exists() and not listed.exists()


def test_patch_deleted_when_b_holds_and_kept_in_shadow(clone: Path, state: Path) -> None:
    _cache(state, {THREAD: "resolved"})
    patch, listed = _patch(state)
    gc = _gc(clone, state, mode="shadow")
    gc.run()
    assert _decision(gc, patch.name).action == "would_delete"
    assert patch.exists() and listed.exists()
    gc = _gc(clone, state)
    gc.run()
    assert not patch.exists() and not listed.exists()


def test_recent_patch_of_an_open_thread_is_kept(clone: Path, state: Path) -> None:
    patch, _ = _patch(state, stamp=datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))
    gc = _gc(clone, state)
    gc.run()
    assert _decision(gc, patch.name).action == "kept" and patch.exists()


def test_remote_refs_are_never_deleted(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    rescue = f"refs/remotes/origin/rescue/{THREAD}/{STAMP}-6bdd353b/01"
    _git(clone, "update-ref", f"refs/remotes/origin/wip/T-old-{STAMP}", sha)
    _git(clone, "update-ref", rescue, sha)
    _git(clone, "branch", "-q", "-D", f"wip/T-old-{STAMP}")
    spy = _Spy()
    gc = _gc(clone, state, now=LATER, git=spy)
    summary = gc.run()
    remote = [d for d in gc.decisions if d.kind == "remote_ref"]
    assert {d.action for d in remote} == {"remote_candidate"}
    assert _ref_exists(clone, rescue)
    assert _ref_exists(clone, f"refs/remotes/origin/wip/T-old-{STAMP}")
    assert not any(c[0] in ("push", "update-ref") and "origin" in " ".join(c) for c in spy.calls)
    assert _decision(gc, "/01").thread_id == THREAD
    assert summary["remote_candidates"] == 2 and summary["notice"]


# -- modes, log and summary -----


def test_off_does_nothing(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    patch, _ = _patch(state)
    lister = _prs([])
    gc = WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode="off",
        list_prs=lister,
        now=lambda: LATER,
    )
    summary = gc.run()
    assert summary["mode"] == "off" and summary["items"] == 0 and summary["notice"] is None
    assert _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}") and patch.exists()
    assert lister.calls == [] and _log(state) == []


def test_shadow_deletes_nothing_and_stays_quiet(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    _stash(clone, "edit")
    patch, _ = _patch(state)
    gc = _gc(clone, state, mode="shadow", now=LATER)
    summary = gc.run()
    assert summary["would_delete"] == 3 and summary["deleted"] == 0
    assert summary["notice"] is None
    assert _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}") and patch.exists()
    assert _git(clone, "stash", "list") != ""
    assert not (state / "wip-exports").exists()


def test_every_decision_is_logged(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    _wip(clone, f"T-new-{datetime.now(UTC):%Y%m%dT%H%M%SZ}", file="k.txt")
    gc = _gc(clone, state, now=datetime.now(UTC) + timedelta(days=31))
    gc.run()
    rows = [r for r in _log(state) if r["action"] != "intent"]
    assert len(rows) == len(gc.decisions) == 2
    intents = [r for r in _log(state) if r["action"] == "intent"]
    assert len(intents) == 2  # one before each delete
    keys = {"at", "mode", "kind", "repo", "ref", "sha", "criteria", "action", "export", "reason"}
    assert all(keys <= set(r) for r in rows)
    assert {r["action"] for r in rows} == {"deleted"}  # both idle 31 days from now


def test_on_notice_names_the_deletions(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    summary = _gc(clone, state, now=LATER).run()
    assert summary["notice"] is not None and "削除 1 件" in summary["notice"]


def test_unreadable_clone_is_an_error_row(tmp_path: Path, state: Path) -> None:
    gc = WipGc(
        clones={PROJECT: tmp_path / "missing"},
        state_dir=state,
        mode="on",
        list_prs=lambda _s, _t: [],
    )
    summary = gc.run()
    assert summary["errors"] == 1 and gc.decisions[0].kind == "clone"


def test_main_prints_one_json_line(
    clone: Path, state: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sweep = tmp_path / "sweep.json"
    sweep.write_text(json.dumps({"clones": {PROJECT: str(clone)}}), encoding="utf-8")
    code = wip_gc.main(["--sweep-config", str(sweep), "--state-dir", str(state), "--mode", "off"])
    out = capsys.readouterr().out.strip().splitlines()
    assert code == 0 and len(out) == 1 and json.loads(out[0])["mode"] == "off"


# -- PR #647 gate round 1: listing cap, export collisions, durable audit --------------------------


class _Proc:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


@pytest.mark.parametrize(
    ("rows", "complete"), [(wip_gc.PR_LIST_LIMIT - 1, True), (wip_gc.PR_LIST_LIMIT, False)]
)
def test_pr_listing_at_the_limit_is_treated_as_unknown(
    monkeypatch: pytest.MonkeyPatch, rows: int, complete: bool
) -> None:
    payload = json.dumps([{"headRefName": f"b{i}", "headRefOid": f"{i:040x}"} for i in range(rows)])
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kw: Any) -> _Proc:
        seen["argv"], seen["timeout"] = argv, kw.get("timeout")
        return _Proc(payload)

    monkeypatch.setattr(subprocess, "run", fake_run)
    got = wip_gc.gh_list_open_prs(SLUG, 7.0)
    assert (got is not None) is complete
    if got is not None:
        assert len(got) == rows
    assert seen["argv"][seen["argv"].index("--limit") + 1] == str(wip_gc.PR_LIST_LIMIT)
    assert seen["timeout"] == 7.0


def _target(state: Path, clone: Path, name: str, sha: str) -> Path:
    stem = f"{wip_gc.safe_name(name)}-{sha}"
    return state / "wip-exports" / wip_gc.clone_id(PROJECT, clone) / f"{stem}.bundle"


@pytest.mark.parametrize("occupant", ["garbage", "other-commit"])
def test_an_existing_export_is_never_replaced(clone: Path, state: Path, occupant: str) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    target = _target(state, clone, f"wip/T-old-{STAMP}", sha)
    target.parent.mkdir(parents=True)
    if occupant == "garbage":
        target.write_bytes(b"not a bundle")
    else:
        _git(clone, "bundle", "create", str(target), "main")
    before = target.read_bytes()
    gc = _gc(clone, state, now=LATER)
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "error" and "not replaced" in d.reason
    assert target.read_bytes() == before
    assert _ref_exists(clone, f"refs/heads/wip/T-old-{STAMP}")
    assert any("not replaced" in r["reason"] for r in _log(state))


def test_an_existing_export_with_exactly_the_sha_is_reused(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-old-{STAMP}")
    target = _target(state, clone, f"wip/T-old-{STAMP}", sha)
    target.parent.mkdir(parents=True)
    _git(clone, "bundle", "create", str(target), f"wip/T-old-{STAMP}", "--not", "main")
    before = target.read_bytes()
    gc = _gc(clone, state, now=LATER)
    gc.run()
    d = _decision(gc, f"T-old-{STAMP}")
    assert d.action == "deleted" and d.export == str(target)
    assert target.read_bytes() == before


def test_clones_sharing_a_basename_do_not_share_exports(tmp_path: Path) -> None:
    a = wip_gc.clone_id("p1", tmp_path / "x" / "impl")
    b = wip_gc.clone_id("p2", tmp_path / "y" / "impl")
    c = wip_gc.clone_id("p1", tmp_path / "y" / "impl")
    assert len({a, b, c}) == 3


def test_stashes_with_one_short_prefix_get_distinct_exports(clone: Path, state: Path) -> None:
    """The export name carries the full object id, so two stash commits that share an 8-char
    prefix cannot land in one file (gate objection 3)."""
    s1, s2 = "ab12cd34" + "0" * 32, "ab12cd34" + "1" * 32
    t1 = _target(state, clone, "stash", s1)
    t2 = _target(state, clone, "stash", s2)
    assert t1 != t2 and t1.parent == t2.parent


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _two_old_branches(clone: Path) -> tuple[str, str]:
    return _wip(clone, f"T-a-{STAMP}", file="a.txt"), _wip(clone, f"T-b-{STAMP}", file="b.txt")


def test_out_of_time_after_a_deletion_leaves_its_row_on_disk(clone: Path, state: Path) -> None:
    _two_old_branches(clone)
    clock = _Clock()
    spy = _Spy()

    def git(repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        res = spy(repo, args, timeout)
        if list(args[:3]) == ["update-ref", "-d", f"refs/heads/wip/T-a-{STAMP}"]:
            clock.t += wip_gc.RUN_DEADLINE_S - 1  # the first delete used up the run's time
        return res

    gc = WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode="on",
        list_prs=_prs([]),
        now=lambda: LATER,
        clock=clock,
        git=git,
    )
    summary = gc.run()
    assert summary["budget_exhausted"] and summary["deleted"] == 1
    rows = _log(state)
    assert [r["action"] for r in rows if r["ref"].endswith(f"T-a-{STAMP}")] == ["intent", "deleted"]
    assert not any(r["ref"].endswith(f"T-b-{STAMP}") for r in rows)
    assert _ref_exists(clone, f"refs/heads/wip/T-b-{STAMP}")


def test_a_kill_mid_run_keeps_the_earlier_deletion_row(clone: Path, state: Path) -> None:
    _two_old_branches(clone)
    clock = _Clock()
    spy = _Spy()
    after_jump: list[float] = []

    def git(repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        if clock.t > 1000.0:
            after_jump.append(timeout)
        if list(args[:2]) == ["bundle", "create"] and f"T-b-{STAMP}" in args[2]:
            raise SystemExit("killed by the wrapper's outer timeout")
        res = spy(repo, args, timeout)
        if list(args[:3]) == ["update-ref", "-d", f"refs/heads/wip/T-a-{STAMP}"]:
            clock.t += 30  # 15 s left: enough to start the next item, which then dies
        return res

    gc = WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode="on",
        list_prs=_prs([]),
        now=lambda: LATER,
        clock=clock,
        git=git,
    )
    with pytest.raises(SystemExit):
        gc.run()
    rows = _log(state)
    deleted = [r for r in rows if r["action"] == "deleted"]
    assert [r["ref"] for r in deleted] == [f"refs/heads/wip/T-a-{STAMP}"]
    assert deleted[0]["export"] and Path(deleted[0]["export"]).is_file()
    # Every call after the jump was bounded by the time left, not the 20 s default.
    assert after_jump and all(t <= wip_gc.RUN_DEADLINE_S - 30 for t in after_jump)


def test_subprocess_timeouts_never_exceed_the_time_left(clone: Path, state: Path) -> None:
    _wip(clone, f"T-old-{STAMP}")
    clock = _Clock()
    spy = _Spy()
    gc = WipGc(
        clones={PROJECT: clone},
        state_dir=state,
        mode="on",
        list_prs=_prs([]),
        now=lambda: LATER,
        clock=clock,
        git=spy,
    )
    clock.t += wip_gc.RUN_DEADLINE_S - 12  # 12 s left when the run starts
    gc.run()
    assert spy.timeouts and max(spy.timeouts) <= 12


# -- PR #647 gate round 2: every loop stops on time, whatever the number of items ---------------


class _SlowAudit(WipGc):
    """Every audit append (an fsync in production) advances the fake clock by ``step``."""

    def __init__(self, *, clock: _Clock, step: float, **kw: Any) -> None:
        super().__init__(clock=clock, **kw)
        self._fake = clock
        self._step = step
        self.appends = 0

    def _append(self, row: dict[str, Any]) -> bool:
        self.appends += 1
        self._fake.t += self._step
        return super()._append(row)


def _slow(clone: Path, state: Path, *, step: float, mode: str, now: datetime, **kw: Any) -> Any:
    clock = _Clock()
    gc = _SlowAudit(
        clones=kw.pop("clones", {PROJECT: clone}),
        state_dir=state,
        mode=mode,
        list_prs=_prs([]),
        now=lambda: now,
        clock=clock,
        step=step,
    )
    return gc, clock


def _many_stashes(clone: Path, n: int) -> None:
    # Distinct commits: the stash reflog drops a repeated sha, so `stash store` cannot fake it.
    for i in range(n):
        _stash(clone, f"edit {i}")


def _assert_bounded(gc: Any, clock: _Clock, summary: dict[str, Any], total: int) -> None:
    assert summary["kind"] == "wip_gc" and summary["budget_exhausted"]
    # The run stopped walking: it ends within one item's time of the deadline.
    assert clock.t - 1000.0 <= wip_gc.RUN_DEADLINE_S
    decided = len([d for d in gc.decisions if d.kind != "clone"])
    assert 0 < decided < total and summary["not_reached"] == total - decided
    counts = [
        r for r in _log(gc._state) if r["action"] == "not_reached" and "clones" not in r["reason"]
    ]
    assert len(counts) == 1 and counts[0]["reason"].startswith(f"not_reached: {total - decided} ")


def test_stash_evaluation_stops_on_time(clone: Path, state: Path) -> None:
    _many_stashes(clone, 25)
    gc, clock = _slow(clone, state, step=3.0, mode="shadow", now=datetime.now(UTC))
    summary = gc.run()
    _assert_bounded(gc, clock, summary, 25)
    assert gc.appends < 16  # not one fsync per entry


def test_stash_deletion_stops_on_time(clone: Path, state: Path) -> None:
    _many_stashes(clone, 10)
    gc, clock = _slow(clone, state, step=5.0, mode="on", now=LATER)
    summary = gc.run()
    _assert_bounded(gc, clock, summary, 10)
    assert summary["deleted"] == 10 - summary["not_reached"]
    assert len(_git(clone, "stash", "list").splitlines()) == summary["not_reached"]


def test_ref_loops_stop_on_time_and_skip_the_rest(clone: Path, state: Path) -> None:
    sha = _wip(clone, f"T-r-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
    for i in range(30):
        _git(clone, "update-ref", f"refs/heads/wip/T-l{i:02d}-{STAMP}", sha)
        _git(clone, "update-ref", f"refs/remotes/origin/wip/T-r{i:02d}-{STAMP}", sha)
    _patch(state)
    clones = {PROJECT: clone, "second": clone.parent / "never-visited"}
    gc, clock = _slow(clone, state, step=2.0, mode="shadow", now=datetime.now(UTC), clones=clones)
    summary = gc.run()
    _assert_bounded(gc, clock, summary, 61)
    assert summary["clones_not_visited"] == 1 and summary["patches_skipped"]
    clone_rows = [
        r for r in _log(state) if r["action"] == "not_reached" and "clones" in r["reason"]
    ]
    assert len(clone_rows) == 1 and "second" in clone_rows[0]["ref"]


def test_patch_loop_stops_on_time(clone: Path, state: Path) -> None:
    for i in range(40):
        _patch(state, thread=f"T-p{i:02d}")
    gc, clock = _slow(clone, state, step=2.0, mode="shadow", now=datetime.now(UTC))
    summary = gc.run()
    _assert_bounded(gc, clock, summary, 40)
