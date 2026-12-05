"""Quarantine export and GC (T-ephemeral-impl-clone-slot-per-thread A5, D-6: Bohr msg-9901 /
msg-9903 / msg-9905, go Einstein msg-9906). Real git throughout."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import clone_slot_gc
from spirrow_mindwire.cli import main
from spirrow_mindwire.clone_retreat import git_env
from spirrow_mindwire.clone_slot_gc import (
    DELETING_DIR,
    EXPORTS_DIR,
    GC_STATE_FILE,
    STATUS_CHANGED,
    STATUS_STUCK,
    STATUS_UNVERIFIED,
    STATUS_VERIFY_TIMEOUT,
    GcResult,
    QuarantineGc,
    export_slot,
    write_manifest,
)

REPO = "r"
AT = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
LATER = AT + timedelta(days=8)
BINARY = bytes(range(256)) * 50
DIFF_CACHED = ("diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "HEAD")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=git_env()
    ).stdout


def _gitb(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, env=git_env()
    ).stdout


@pytest.fixture(autouse=True)
def _autocrlf_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # T-pytest-host-locale-and-autocrlf-dependence (Bohr msg-10759 §2(i)): Git for Windows ships
    # `core.autocrlf=true` in its system config, and every git call here inherits os.environ
    # (git_env() copies it; the plain clones use it directly). These variables outrank system,
    # global and local config, so the byte comparisons below do not depend on the host. Unlike
    # GIT_CONFIG_NOSYSTEM this keeps the rest of the system config (core.longpaths and the like).
    # The one test that needs `true` overrides GIT_CONFIG_VALUE_0 itself.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.invalid")
    _git(seed, "config", "user.name", "t")
    (seed / "a.txt").write_text("base\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    return bare


def _slot(tmp_path: Path, origin: Path, name: str = "slot-01") -> Path:
    slot = tmp_path / "slots" / REPO / name
    slot.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(slot)], check=True)
    _git(slot, "config", "user.email", "t@example.invalid")
    _git(slot, "config", "user.name", "t")
    return slot


def _dirty(slot: Path, *, commit: bool = True) -> None:
    if commit:
        (slot / "c.txt").write_text("local only\n", encoding="utf-8")
        _git(slot, "add", "c.txt")
        _git(slot, "commit", "-q", "-m", "local")
    (slot / "a.txt").write_text("changed\n", encoding="utf-8")
    (slot / "new.bin").write_bytes(BINARY)  # untracked, only in the slot


def _quarantine(
    tmp_path: Path, slot: Path, at: datetime = AT, **kw: object
) -> tuple[Path, dict[str, Any]]:
    exports = tmp_path / "state" / EXPORTS_DIR
    res = export_slot(slot, exports, REPO, f"{slot.name}-T-a", **kw)  # type: ignore[arg-type]
    target = tmp_path / "slots" / "_quarantine" / REPO / f"{slot.name}-T-a-{at:%Y%m%d%H%M%S}"
    target.parent.mkdir(parents=True, exist_ok=True)
    slot.rename(target)
    mp = write_manifest(res, target, at)
    assert mp is not None
    return target, json.loads(mp.read_text(encoding="utf-8"))


def _gc(tmp_path: Path, now: datetime = LATER, **kw: object) -> QuarantineGc:
    return QuarantineGc(
        slots_root=tmp_path / "slots",
        state_dir=tmp_path / "state",
        clock=lambda: now,
        **kw,  # type: ignore[arg-type]
    )


def _reasons(res: object) -> dict[str, str]:
    return {n["path"]: n["reason"] for n in res.notices}  # type: ignore[attr-defined]


# --- export -----------------------------------------------------------------------------


def test_export_is_complete_with_contents_and_bundle(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    head = _git(slot, "rev-parse", "HEAD").strip()
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    assert m["head"] == head and m["local_commits"] == [head]
    assert m["quarantine_path"] == str(target)
    assert m["bundle"]["verify"] == "ok"
    assert "restore_checked" not in m  # msg-9905 Obj-3-1: only checks that ran
    untracked = {e["path"]: e["sha256"] for e in m["untracked"]}
    assert untracked == {"new.bin": hashlib.sha256(BINARY).hexdigest()}
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    with tarfile.open(base / m["untracked_tar"]["file"]) as tar:
        member = tar.extractfile("new.bin")
        assert member is not None and member.read() == BINARY


def test_restore_from_bundle_patch_and_tar_matches_the_quarantine(
    tmp_path: Path, origin: Path
) -> None:
    # msg-9903 §1 / msg-9905: clone anew, then bundle, patch, tar, and compare.
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, m = _quarantine(tmp_path, slot)
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", str(origin), str(restored)], check=True)
    bundle = base / m["bundle"]["file"]
    _git(restored, "fetch", "-q", str(bundle), f"{m['head']}")
    _git(restored, "checkout", "-q", "--detach", str(m["head"]))
    _apply(restored, base / m["index_patch"]["file"], "--cached")
    _apply(restored, base / m["patch"]["file"])
    with tarfile.open(base / m["untracked_tar"]["file"]) as tar:
        tar.extractall(restored, filter="data")
    diff = ("diff", "--binary", "--no-color", "--no-ext-diff", "HEAD")
    assert _git(restored, "rev-parse", "HEAD") == _git(target, "rev-parse", "HEAD")
    assert _git(restored, "rev-list", "HEAD", "--not", "--remotes") == _git(
        target, "rev-list", "HEAD", "--not", "--remotes"
    )
    assert _gitb(restored, *diff) == _gitb(target, *diff)
    assert _gitb(restored, *DIFF_CACHED) == _gitb(target, *DIFF_CACHED)
    assert (restored / "new.bin").read_bytes() == (target / "new.bin").read_bytes()


def test_export_over_the_untracked_cap_is_incomplete(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    _, m = _quarantine(tmp_path, slot, untracked_cap=10)
    assert m["complete"] is False and "untracked_cap" in m["incomplete_reasons"]


def test_export_of_a_non_repository_is_incomplete_and_never_raises(tmp_path: Path) -> None:
    d = tmp_path / "slots" / REPO / "slot-01"
    d.mkdir(parents=True)
    res = export_slot(d, tmp_path / "state" / EXPORTS_DIR, REPO, "slot-01-x")
    assert res.complete is False


def _apply(repo: Path, patch: Path, *flags: str) -> None:
    if patch.stat().st_size:  # an empty patch has nothing to apply
        _git(repo, "apply", *flags, "--binary", str(patch))


def test_staged_version_unlike_the_worktree_is_exported_and_restored(
    tmp_path: Path, origin: Path
) -> None:
    # #600 gate Obj-1: stage B, then put the work tree back to HEAD's A. `git diff HEAD` is empty
    # for that file; the index patch is the only copy of B. A second file differs in all three.
    slot = _slot(tmp_path, origin)
    (slot / "a.txt").write_text("staged B\n", encoding="utf-8")
    _git(slot, "add", "a.txt")
    (slot / "a.txt").write_text("base\n", encoding="utf-8")
    (slot / "d.txt").write_text("v1\n", encoding="utf-8")
    _git(slot, "add", "d.txt")
    (slot / "d.txt").write_text("v2\n", encoding="utf-8")
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    assert b"staged B" in (base / m["index_patch"]["file"]).read_bytes()
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", str(origin), str(restored)], check=True)
    _git(restored, "checkout", "-q", "--detach", str(m["head"]))
    _apply(restored, base / m["index_patch"]["file"], "--cached")
    _apply(restored, base / m["patch"]["file"])
    assert _git(restored, "show", ":a.txt") == "staged B\n"
    assert (restored / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert _git(restored, "show", ":d.txt") == "v1\n"
    assert (restored / "d.txt").read_text(encoding="utf-8") == "v2\n"
    diff = ("diff", "--binary", "--no-color", "--no-ext-diff", "HEAD")
    assert _gitb(restored, *diff) == _gitb(target, *diff)
    assert _gitb(restored, *DIFF_CACHED) == _gitb(target, *DIFF_CACHED)


def test_index_change_after_quarantine_is_kept(tmp_path: Path, origin: Path) -> None:
    # #600 gate Obj-1: the work tree is unchanged, only the index moved.
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    _git(target, "add", "a.txt")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}


def test_assume_unchanged_entry_makes_the_export_incomplete(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _git(slot, "update-index", "--assume-unchanged", "a.txt")
    (slot / "a.txt").write_text("hidden from git diff\n", encoding="utf-8")
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is False and "assume_unchanged" in m["incomplete_reasons"]
    assert target.is_dir() and _reasons(_gc(tmp_path).run()) == {str(target): "export_incomplete"}


def _symlink_or_skip(link: Path, to: str) -> None:
    try:
        link.symlink_to(to)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"symlinks unavailable: {exc}")


@pytest.mark.parametrize("direction", ["file_to_symlink", "symlink_to_file"])
def test_untracked_type_change_after_quarantine_is_kept(
    tmp_path: Path, origin: Path, direction: str
) -> None:
    # #600 gate Obj-3: a regular file holding "target" and a symlink to "target" hash the same.
    slot = _slot(tmp_path, origin)
    if direction == "file_to_symlink":
        (slot / "lnk").write_text("target", encoding="utf-8")
    else:
        _symlink_or_skip(slot / "lnk", "target")
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    (entry,) = m["untracked"]
    assert entry["type"] == ("file" if direction == "file_to_symlink" else "symlink")
    (target / "lnk").unlink()
    if direction == "file_to_symlink":
        _symlink_or_skip(target / "lnk", "target")
    else:
        (target / "lnk").write_text("target", encoding="utf-8")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}


def test_untracked_entry_without_a_type_is_unverified(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, m = _quarantine(tmp_path, slot)
    (mp,) = list((tmp_path / "state" / EXPORTS_DIR / REPO).glob("*.manifest.json"))
    for e in m["untracked"]:
        del e["type"]
    mp.write_text(json.dumps(m), encoding="utf-8")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_UNVERIFIED}


def test_export_past_its_deadline_is_incomplete(tmp_path: Path, origin: Path) -> None:
    # #600 gate Obj-4: one deadline for the whole export, not one per git call.
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    res = export_slot(
        slot, tmp_path / "state" / EXPORTS_DIR, REPO, "x", deadline=time.monotonic() - 1
    )
    assert res.complete is False
    assert any(r.startswith("export_timeout") for r in res.manifest["incomplete_reasons"])


def test_export_stops_mid_content_at_the_deadline(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    (slot / "big.bin").write_bytes(b"\x00" * (4 * 1024 * 1024))
    calls = [0]

    def mono() -> float:
        calls[0] += 1
        return 0.0 if calls[0] < 20 else 1000.0

    res = export_slot(
        slot, tmp_path / "state" / EXPORTS_DIR, REPO, "x", deadline=500.0, monotonic=mono
    )
    assert res.complete is False
    assert any(r.startswith("export_timeout") for r in res.manifest["incomplete_reasons"])


def test_size_cap_is_checked_before_any_content_is_read(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spirrow_mindwire.clone_slot_gc as gc

    class _NoRead:
        def __init__(self, *a: object) -> None:
            raise AssertionError("content read despite the cap")

    monkeypatch.setattr(gc, "_DeadlineReader", _NoRead)
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    res = export_slot(slot, tmp_path / "state" / EXPORTS_DIR, REPO, "x", untracked_cap=10)
    reasons = res.manifest["incomplete_reasons"]
    assert "untracked_cap" in reasons and not any(r.startswith("export_error") for r in reasons)


def test_export_deadline_leaves_the_reserve_inside_the_wrapper_bound() -> None:
    import re

    from spirrow_mindwire.clone_slot_gc import (
        EXPORT_BUDGET_S,
        EXPORT_RESERVE_S,
        FINISH_ALLOWANCE_S,
        export_deadline,
    )

    ps1 = Path(__file__).resolve().parents[1] / "deploy" / "run-conductor-scheduled.ps1"
    found = re.search(r"^\$SlotFinishTimeoutSeconds = (\d+)", ps1.read_text(encoding="utf-8"), re.M)
    assert found is not None and float(found.group(1)) == FINISH_ALLOWANCE_S
    assert 0 < EXPORT_RESERVE_S < FINISH_ALLOWANCE_S
    assert export_deadline(0.0, FINISH_ALLOWANCE_S, 0.0) == EXPORT_BUDGET_S
    late = export_deadline(0.0, FINISH_ALLOWANCE_S, 200.0)
    assert late == FINISH_ALLOWANCE_S - EXPORT_RESERVE_S


# --- GC: deletes only what is verified ----------------------------------------------------


def test_verified_old_quarantine_is_deleted_and_exports_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, m = _quarantine(tmp_path, slot)
    res = _gc(tmp_path).run()
    assert not target.exists()
    assert not (tmp_path / "slots" / "_quarantine" / DELETING_DIR / REPO / target.name).exists()
    assert res.notices == [] and len(res.deleted) == 1
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    assert (base / m["patch"]["file"]).is_file()  # the saved copy stays


def test_young_quarantine_under_the_count_is_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    res = _gc(tmp_path, now=AT + timedelta(days=1)).run()
    assert target.is_dir() and res.deleted == [] and res.notices == []


def test_without_manifest_kept_and_noticed_not_counted(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target = tmp_path / "slots" / "_quarantine" / REPO / "slot-01-pre-a5"
    target.parent.mkdir(parents=True)
    slot.rename(target)
    res = _gc(tmp_path).run()
    assert target.is_dir()
    assert _reasons(res) == {str(target): "no_manifest"}


def test_local_commits_without_bundle_are_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, m = _quarantine(tmp_path, slot)
    (tmp_path / "state" / EXPORTS_DIR / REPO / m["bundle"]["file"]).unlink()
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_UNVERIFIED}


def test_tracked_change_after_quarantine_is_kept(tmp_path: Path, origin: Path) -> None:
    # Einstein msg-9902: HEAD and untracked files unchanged, a tracked file changed.
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    (target / "a.txt").write_text("changed again\n", encoding="utf-8")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}
    again = _gc(tmp_path).run()  # stays kept, same notice signature (sent once by the wrapper)
    assert target.is_dir() and again.notices == res.notices


def test_untracked_change_after_quarantine_is_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    (target / "new.bin").write_bytes(b"other")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}


def test_unreadable_diff_is_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    (target / ".git" / "HEAD").write_text("garbage\n", encoding="utf-8")
    res = _gc(tmp_path).run()
    assert target.is_dir()
    assert _reasons(res)[str(target)] in (STATUS_UNVERIFIED, STATUS_CHANGED)


def test_incomplete_export_is_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot, untracked_cap=10)
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): "export_incomplete"}


# --- GC: count, bounds, _deleting ----------------------------------------------------------


def test_count_limit_counts_only_verified_and_carries_over(tmp_path: Path, origin: Path) -> None:
    # #600 gate Obj-2: a quarantine counts towards the 10 only once its verification completed;
    # the 3-per-tick bound covers pre-verification and verify-then-delete together.
    targets = []
    for n in range(14):
        slot = _slot(tmp_path, origin, f"slot-{n + 1:02d}")
        (slot / "u.txt").write_text(f"{n}\n", encoding="utf-8")
        targets.append(_quarantine(tmp_path, slot, at=AT + timedelta(minutes=n))[0])
    young = AT + timedelta(days=1)  # none is older than 7 days: only the count makes them due
    first = _gc(tmp_path, now=young).run()
    assert first.deleted == [] and first.verified == 3  # nothing is counted before it is verified
    for _ in range(12):
        res = _gc(tmp_path, now=young).run()
        assert res.verified <= 3 and res.notices == []
    assert [t.exists() for t in targets[:4]] == [False] * 4
    assert all(t.exists() for t in targets[4:])
    assert len(list((tmp_path / "slots" / "_quarantine" / REPO).iterdir())) == 10


def test_unverifiable_newer_quarantines_do_not_make_a_valid_older_one_due(
    tmp_path: Path, origin: Path
) -> None:
    # #600 gate Obj-2's case: eleven young quarantines, the oldest valid, the ten newer ones
    # with their bundles gone. Only one is verifiably deletable, so nothing is over the 10.
    targets = []
    for n in range(11):
        slot = _slot(tmp_path, origin, f"slot-{n + 1:02d}")
        _dirty(slot)
        target, m = _quarantine(tmp_path, slot, at=AT + timedelta(minutes=n))
        if n > 0:
            (tmp_path / "state" / EXPORTS_DIR / REPO / m["bundle"]["file"]).unlink()
        targets.append(target)
    young = AT + timedelta(days=1)
    last = None
    for _ in range(8):
        last = _gc(tmp_path, now=young).run()
        assert last.deleted == []
    assert all(t.is_dir() for t in targets)
    assert last is not None
    assert _reasons(last) == {str(t): STATUS_UNVERIFIED for t in targets[1:]}


class _Clock:
    def __init__(self, step: float) -> None:
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


def test_deletion_stops_at_the_deadline_and_resumes_under_deleting(
    tmp_path: Path, origin: Path
) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    files = sum(1 for p in target.rglob("*") if p.is_file())
    removed: list[Path] = []
    clock = _Clock(0.0)

    def remove(p: Path) -> None:
        removed.append(p)
        if len(removed) == 2:
            clock.step = 100.0  # the deadline passes after the second file
        Path(p).unlink()

    first = _gc(tmp_path, monotonic=clock, remove=remove).run()
    deleting = tmp_path / "slots" / "_quarantine" / DELETING_DIR / REPO / target.name
    assert not target.exists() and deleting.is_dir()  # renamed first: never a restore candidate
    assert first.deleting_pending == 1 and len(removed) < files
    second = _gc(tmp_path).run()  # a fresh tick finishes it; it is not noticed as "no manifest"
    assert not deleting.exists() and second.notices == []
    assert str(deleting) in second.deleted


def test_deleting_entries_are_never_restore_candidates(tmp_path: Path) -> None:
    leftover = tmp_path / "slots" / "_quarantine" / DELETING_DIR / REPO / "slot-01-x"
    leftover.mkdir(parents=True)
    (leftover / "f").write_text("x", encoding="utf-8")
    res = _gc(tmp_path).run()
    assert res.notices == [] and not leftover.exists()


def test_verification_timing_out_three_times_is_kept_and_noticed_once(
    tmp_path: Path, origin: Path
) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    results = [_gc(tmp_path, budget_s=0.5, monotonic=_Clock(0.3)).run() for _ in range(4)]
    assert target.is_dir()
    assert [len(r.notices) for r in results[:2]] == [0, 0]
    assert _reasons(results[2]) == {str(target): STATUS_VERIFY_TIMEOUT}
    assert results[3].notices == results[2].notices  # same key + signature: sent once
    state = json.loads((tmp_path / "state" / GC_STATE_FILE).read_text(encoding="utf-8"))
    assert any(v.get("status") == STATUS_VERIFY_TIMEOUT for v in state.values())
    # kept whatever the age: a later tick with a normal budget does not delete it
    assert _gc(tmp_path, now=LATER + timedelta(days=30)).run().deleted == []


def test_rename_failing_three_times_is_gc_stuck(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)

    def refuse(src: Path, dst: Path) -> None:
        raise PermissionError("in use")

    results = [_gc(tmp_path, rename=refuse).run() for _ in range(3)]
    assert target.is_dir()
    assert _reasons(results[2]) == {str(target): STATUS_STUCK}


def test_leased_path_is_not_deleted(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    target, _ = _quarantine(tmp_path, slot)
    res = _gc(tmp_path, leased_paths=[target]).run()
    assert target.is_dir() and res.deleted == []


# --- CLI ----------------------------------------------------------------------------------


def test_cli_prints_summary_and_appends_a_gc_row(
    tmp_path: Path, origin: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slot = _slot(tmp_path, origin)
    _dirty(slot)
    _quarantine(tmp_path, slot, at=datetime.now(UTC) - timedelta(days=8))
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "quarantine-gc",
                "--slots-root", str(tmp_path / "slots"),
                "--state-dir", str(tmp_path / "state"),
            ]
        )  # fmt: skip
    assert exc.value.code == 0
    (line,) = [
        ln
        for ln in capsys.readouterr().out.splitlines()
        if ln.startswith("MINDWIRE_QUARANTINE_GC ")
    ]
    payload = json.loads(line.removeprefix("MINDWIRE_QUARANTINE_GC "))
    assert len(payload["deleted"]) == 1 and payload["notices"] == []
    rows = (tmp_path / "state" / "clone-retreats.jsonl").read_text(encoding="utf-8").splitlines()
    row = json.loads(rows[-1])
    assert row["kind"] == "quarantine_gc" and row["deleted"] == payload["deleted"]


# --- #600 gate round 2 --------------------------------------------------------------------


def test_textconv_driver_does_not_hide_changes_from_the_patch(tmp_path: Path, origin: Path) -> None:
    # Obj-2-1: a textconv that maps every version to the same text would make `git diff` empty.
    slot = _slot(tmp_path, origin)
    (slot / "doc.doc").write_bytes(b"version one\n")
    _git(slot, "add", "doc.doc")
    _git(slot, "commit", "-q", "-m", "doc")
    (slot / ".git" / "info" / "attributes").write_text("*.doc diff=conv\n", encoding="utf-8")
    _git(slot, "config", "diff.conv.textconv", "echo SAME #")
    (slot / "doc.doc").write_bytes(b"version two\n")
    (slot / "a.txt").write_text("staged\n", encoding="utf-8")
    _git(slot, "add", "a.txt")
    _git(slot, "add", "doc.doc")
    (slot / "doc.doc").write_bytes(b"version three\n")
    # The driver is live: with textconv the change is invisible to a plain diff.
    assert b"version" not in _gitb(slot, "diff", "--binary", "HEAD")
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", str(origin), str(restored)], check=True)
    _git(restored, "fetch", "-q", str(base / m["bundle"]["file"]), "HEAD")
    _git(restored, "checkout", "-q", "--detach", str(m["head"]))
    _apply(restored, base / m["index_patch"]["file"], "--cached")
    _apply(restored, base / m["patch"]["file"])
    assert _gitb(restored, "show", ":doc.doc") == b"version two\n"
    assert (restored / "doc.doc").read_bytes() == (target / "doc.doc").read_bytes()
    assert _git(restored, "show", ":a.txt") == "staged\n"
    res = _gc(tmp_path).run()  # and the verification agrees, so it is deletable
    assert res.notices == [] and not target.exists()


def _gitf(repo: Path, *args: str) -> bytes:
    # The documented restore: every command under `-c core.autocrlf=false`, which outranks the
    # GIT_CONFIG_* variables the fixtures set.
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env=git_env(),
    ).stdout


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def test_autocrlf_true_restore_matches_in_git_content_not_bytes(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # T-pytest-host-locale-and-autocrlf-dependence (Einstein msg-10760 Obj-1-1, msg-10765
    # Obj-2-1; Bohr msg-10764 / msg-10766): on an autocrlf=true host, LF content can land in the
    # work tree (an editor or generator writing LF), against an LF blob or a CRLF blob. Restored
    # with conversion off, git's view of the content must equal the export under either
    # core.autocrlf, and GC verification must pass. Work-tree line-ending BYTES are not
    # guaranteed by a patch restore, so they are only compared after CRLF -> LF normalisation.
    setup = _slot(tmp_path, origin, "setup")
    (setup / "lf.txt").write_bytes(b"x\n")
    (setup / "crlf.txt").write_bytes(b"x\r\n")
    _git(setup, "add", "lf.txt", "crlf.txt")  # the autouse fixture has autocrlf=false here
    _git(setup, "commit", "-q", "-m", "blobs")
    _git(setup, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    slot = _slot(tmp_path, origin)
    assert _gitb(slot, "show", "HEAD:lf.txt") == b"x\n"  # the setup itself
    assert _gitb(slot, "show", "HEAD:crlf.txt") == b"x\r\n"
    for n in ("lf.txt", "crlf.txt"):
        (slot / n).write_bytes(b"lf edit\nline2\n")
    (slot / "s.txt").write_bytes(b"staged one\n")
    _git(slot, "add", "s.txt")
    (slot / "s.txt").write_bytes(b"staged one\nworktree two\n")
    staged = _gitb(slot, "show", ":s.txt")
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    # Kept past GC, which deletes the target: the bytes to compare against.
    kept = {n: (target / n).read_bytes() for n in ("lf.txt", "crlf.txt", "s.txt")}
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    restored = tmp_path / "restored"
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "clone", "-q", str(origin), str(restored)],
        check=True,
        env=git_env(),
    )
    if m.get("bundle"):
        _gitf(restored, "fetch", "-q", str(base / m["bundle"]["file"]), "HEAD")
    _gitf(restored, "checkout", "-q", "--detach", str(m["head"]))
    for key, flags in (("index_patch", ("--cached",)), ("patch", ())):
        p = base / m[key]["file"]
        if p.stat().st_size:
            _gitf(restored, "apply", *flags, "--binary", str(p))
    # Git content (guaranteed): each whole diff, with the product's own arguments, hashes as the
    # manifest records — the work-tree patch under both settings, the index patch under true.
    checks = (
        ("true", "patch", clone_slot_gc._DIFF),
        ("false", "patch", clone_slot_gc._DIFF),
        ("true", "index_patch", clone_slot_gc._DIFF_INDEX),
    )
    for value, key, args in checks:
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", value)
        got = hashlib.sha256(_gitb(restored, *args)).hexdigest()
        assert got == m[key]["sha256"], (value, key)
        assert _gitb(restored, "show", ":s.txt") == staged, value
    # Bytes (not guaranteed): equal once CRLF is normalised to LF. Which side carries CRLF is
    # git's conversion behaviour and is deliberately not pinned.
    for n, data in kept.items():
        assert _lf((restored / n).read_bytes()) == _lf(data), n
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    res = _gc(tmp_path).run()  # the product's verification agrees under autocrlf=true
    assert res.notices == [] and not target.exists()


def _two_stashes(slot: Path) -> list[str]:
    (slot / "a.txt").write_text("stash one\n", encoding="utf-8")
    _git(slot, "stash", "-q")
    (slot / "a.txt").write_text("stash two\n", encoding="utf-8")
    _git(slot, "stash", "-q")
    return _git(slot, "reflog", "show", "--format=%H", "refs/stash").split()


def test_every_stash_entry_is_exported_and_restored(tmp_path: Path, origin: Path) -> None:
    # Obj-2-2: the older stash lives only in the reflog and is not an ancestor of the newest.
    slot = _slot(tmp_path, origin)
    stashes = _two_stashes(slot)
    assert len(stashes) == 2
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    assert m["stash"] == stashes and set(stashes) <= set(m["local_commits"])
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", str(origin), str(restored)], check=True)
    _git(restored, "config", "user.email", "t@example.invalid")
    _git(restored, "config", "user.name", "t")
    _git(restored, "fetch", "-q", str(base / m["bundle"]["file"]), "refs/stash")
    for sha in reversed(m["stash"]):  # oldest first, so stash@{0} ends up the newest
        _git(restored, "stash", "store", "-m", "restored", sha)
    assert _git(restored, "reflog", "show", "--format=%H", "refs/stash").split() == stashes
    assert _git(restored, "show", "stash@{1}:a.txt") == "stash one\n"
    assert _git(restored, "show", "stash@{0}:a.txt") == "stash two\n"
    res = _gc(tmp_path).run()
    assert res.notices == [] and not target.exists()


def test_dropping_an_older_stash_after_quarantine_is_kept(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _two_stashes(slot)
    target, _ = _quarantine(tmp_path, slot)
    _git(target, "stash", "drop", "-q", "stash@{1}")
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}


def _stash_without_reflog(slot: Path) -> str:
    (slot / "a.txt").write_text("stash no log\n", encoding="utf-8")
    _git(slot, "stash", "-q")
    tip = _git(slot, "rev-parse", "refs/stash").strip()
    log = slot / ".git" / "logs" / "refs" / "stash"
    log.unlink()  # the ref stays; the reflog is gone
    assert _git(slot, "reflog", "show", "--format=%H", "refs/stash").split() == []
    return tip


def test_stash_ref_without_reflog_is_still_exported(tmp_path: Path, origin: Path) -> None:
    # Round 3 Obj-1: `git reflog show` succeeds with empty output; the tip must not be lost.
    slot = _slot(tmp_path, origin)
    tip = _stash_without_reflog(slot)
    target, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    assert m["stash"] == [tip] and tip in m["local_commits"]
    base = tmp_path / "state" / EXPORTS_DIR / REPO
    restored = tmp_path / "restored"
    subprocess.run(["git", "clone", "-q", str(origin), str(restored)], check=True)
    _git(restored, "config", "user.email", "t@example.invalid")
    _git(restored, "config", "user.name", "t")
    _git(restored, "fetch", "-q", str(base / m["bundle"]["file"]), "refs/stash")
    _git(restored, "stash", "store", "-m", "restored", m["stash"][0])
    assert _git(restored, "show", "stash@{0}:a.txt") == "stash no log\n"
    res = _gc(tmp_path).run()
    assert res.notices == [] and not target.exists()


def test_stash_tip_moved_without_reflog_after_quarantine_is_kept(
    tmp_path: Path, origin: Path
) -> None:
    slot = _slot(tmp_path, origin)
    _stash_without_reflog(slot)
    target, _ = _quarantine(tmp_path, slot)
    head = _git(target, "rev-parse", "HEAD").strip()
    _git(target, "update-ref", "--no-deref", "refs/stash", head)  # no reflog written
    res = _gc(tmp_path).run()
    assert target.is_dir() and _reasons(res) == {str(target): STATUS_CHANGED}


def test_directory_only_tree_deletion_stops_at_the_deadline_and_resumes(tmp_path: Path) -> None:
    # Obj-2-3: empty directories only. The walk itself and every rmdir check the clock.
    d = tmp_path / "big"
    for i in range(20):
        for j in range(5):
            (d / f"d{i}" / f"e{j}").mkdir(parents=True)
    total = sum(1 for _ in d.rglob("*"))
    clock = _Clock(1.0)
    gc = _gc(tmp_path, monotonic=clock)
    rec: dict[str, Any] = {}
    assert gc._delete_tree(d, rec, GcResult(), deadline=30.0) is False
    left = sum(1 for _ in d.rglob("*"))
    assert d.is_dir() and 0 < left < total and rec == {}
    assert clock.t <= 31.0  # stopped at the first clock reading past the deadline
    assert gc._delete_tree(d, rec, GcResult(), deadline=clock.t + 10_000) is True
    assert not d.exists()


def _empty_untracked(slot: Path, n: int) -> None:
    for i in range(n):
        (slot / f"e{i:03}.txt").write_bytes(b"")


def test_tar_overhead_counts_towards_the_total_cap(tmp_path: Path, origin: Path) -> None:
    # Obj-2-4: no local-only commits, so nothing after the tar would check the total.
    slot = _slot(tmp_path, origin)
    _empty_untracked(slot, 30)
    target, m = _quarantine(tmp_path, slot, total_cap=4096)
    assert m["local_commits"] == []
    assert m["complete"] is False and "total_cap" in m["incomplete_reasons"]
    assert m["untracked_tar"] is None  # refused before writing
    res = _gc(tmp_path).run()
    assert target.is_dir() and str(target) in _reasons(res)


def test_written_tar_over_the_total_cap_is_incomplete(
    tmp_path: Path, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Obj-2-4: the written size is checked as well, whatever the estimate said.
    monkeypatch.setattr(clone_slot_gc, "_tar_estimate", lambda *_a: 0)
    slot = _slot(tmp_path, origin)
    _empty_untracked(slot, 30)
    _, m = _quarantine(tmp_path, slot, total_cap=4096)
    assert m["local_commits"] == [] and m["untracked_tar"]["bytes"] > 4096
    assert m["complete"] is False and m["incomplete_reasons"] == ["total_cap"]


def test_tar_estimate_is_not_below_the_written_size(tmp_path: Path, origin: Path) -> None:
    slot = _slot(tmp_path, origin)
    _empty_untracked(slot, 30)
    (slot / ("long" * 40 + ".bin")).write_bytes(BINARY)
    _, m = _quarantine(tmp_path, slot)
    assert m["complete"] is True, m["incomplete_reasons"]
    kinds = [(str(e["path"]), str(e["type"]), bool(e["exec"])) for e in m["untracked"]]
    sizes = {n: (len(BINARY) if n.endswith(".bin") else 0) for n, _k, _e in kinds}
    assert len(kinds) == 31
    assert clone_slot_gc._tar_estimate(kinds, sizes) >= m["untracked_tar"]["bytes"]
