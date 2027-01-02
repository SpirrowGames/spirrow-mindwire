"""PR 1b wiring: the gatherer reads the full PR diff and the verified head from the bare copy."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from spirrow_mindwire.naysayer import bare_repository as br
from spirrow_mindwire.naysayer.gather_pr import GatherInput, make_pr_gatherer

SLUG = "acme/widget#7"
#: Longer than the prompt's 150k diff cut-off, and sorted before ``z.py`` in the diff.
PAD_LINES = 6000


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return out.stdout


@pytest.fixture()
def upstream(tmp_path: Path) -> tuple[Path, str, str]:
    """A local "GitHub" with ``refs/pull/7/head``, and the full base..head diff."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / "z.py").write_text("def late():\n    return 1\n", encoding="utf-8")
    (work / "caller.py").write_text("from z import late\nlate()\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "base")
    pad = "".join(f"padding line {i:05d} " + "x" * 20 + "\n" for i in range(PAD_LINES))
    (work / "a_pad.txt").write_text(pad, encoding="utf-8")
    (work / "z.py").write_text("def late():\n    return 2\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "head")
    head = _git(work, "rev-parse", "HEAD").strip()
    diff = _git(work, "diff", "HEAD~1", "HEAD")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(remote))
    _git(remote, "update-ref", "refs/pull/7/head", head)
    return remote, head, diff


def _redirecting_git(remote: Path) -> br.Git:
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{remote.as_posix()}.insteadOf",
        "GIT_CONFIG_VALUE_0": br.remote_url(br.parse_pr_slug(SLUG)),
        "GIT_TERMINAL_PROMPT": "0",
    }

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], capture_output=True, env=env, check=False)

    return run


def test_change_after_the_prompt_cut_off_is_attached(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    remote, head, diff = upstream
    assert len(diff) > 150_000 and diff.index("z.py") > 150_000
    gather = make_pr_gatherer(tmp_path / "data", git=_redirecting_git(remote))
    got = gather(SLUG, head, GatherInput(diff, lambda _p: True))
    assert got is not None
    paths = {(a.path, a.start, a.end) for a in got.attachments}
    assert ("z.py", 1, 2) in paths  # the whole changed function, beyond the cut-off
    assert any(a.path == "caller.py" for a in got.attachments)  # its caller, by name


def test_ignored_paths_are_not_attached(tmp_path: Path, upstream: tuple[Path, str, str]) -> None:
    remote, head, diff = upstream
    gather = make_pr_gatherer(tmp_path / "data", git=_redirecting_git(remote))
    got = gather(SLUG, head, GatherInput(diff, lambda p: p != "caller.py"))
    assert got is not None
    assert not any(a.path == "caller.py" for a in got.attachments)


def test_head_mismatch_is_gather_failed(
    tmp_path: Path, upstream: tuple[Path, str, str], caplog: pytest.LogCaptureFixture
) -> None:
    remote, _head, diff = upstream
    gather = make_pr_gatherer(tmp_path / "data", git=_redirecting_git(remote))
    assert gather(SLUG, "0" * 40, GatherInput(diff, lambda _p: True)) is None
    assert "reason=head_mismatch" in caplog.text


def test_unreachable_origin_is_gather_failed(
    tmp_path: Path, upstream: tuple[Path, str, str]
) -> None:
    _remote, head, diff = upstream
    gather = make_pr_gatherer(tmp_path / "data", git=_redirecting_git(tmp_path / "missing.git"))
    assert gather(SLUG, head, GatherInput(diff, lambda _p: True)) is None


def test_stalled_git_is_killed_and_reported() -> None:
    # PR round 1 Obj-6: a process that never finishes is killed at the deadline, exit 124.
    import os
    import sys
    import time

    from spirrow_mindwire.naysayer.repo_read import GIT_TIMEOUT_EXIT, run_bounded

    t0 = time.monotonic()
    out = run_bounded([sys.executable, "-c", "import time; time.sleep(60)"], os.environ, 0.5)
    assert out.returncode == GIT_TIMEOUT_EXIT
    assert time.monotonic() - t0 < 20


def test_timed_out_fetch_is_gather_failed(
    tmp_path: Path, upstream: tuple[Path, str, str], caplog: pytest.LogCaptureFixture
) -> None:
    # PR round 2 Obj-4: the clone succeeds against the real remote; only fetch times out.
    from spirrow_mindwire.naysayer.repo_read import GIT_TIMEOUT_EXIT

    remote, head, diff = upstream
    real = _redirecting_git(remote)
    seen: list[str] = []

    def stalled_fetch(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        seen.append(" ".join(args))
        if "fetch" in args:
            return subprocess.CompletedProcess(list(args), GIT_TIMEOUT_EXIT, b"", b"timeout")
        return real(args)

    gather = make_pr_gatherer(tmp_path / "data", git=stalled_fetch)
    assert gather(SLUG, head, GatherInput(diff, lambda _p: True)) is None
    assert any("fetch" in a for a in seen)
    assert "reason=fetch_failed" in caplog.text


def test_output_over_the_cap_is_cut_while_reading() -> None:
    # PR round 2 Obj-1: stdout past the cap is never held; the producer is killed, exit 125.
    import sys
    import time

    from spirrow_mindwire.naysayer.repo_read import GIT_OUTPUT_LIMIT_EXIT, run_bounded

    prog = "import sys\nwhile True:\n    sys.stdout.buffer.write(b'x' * 65536)\n"
    t0 = time.monotonic()
    out = run_bounded([sys.executable, "-c", prog], os.environ, 60.0, max_output=1_000_000)
    assert out.returncode == GIT_OUTPUT_LIMIT_EXIT
    assert out.stdout == b""
    assert time.monotonic() - t0 < 30


def test_descendant_holding_the_pipe_does_not_hang_cleanup() -> None:
    # PR round 2 Obj-3: a grandchild that keeps the inherited pipe open (and escapes the kill
    # on Windows, or by its own session on POSIX) cannot hold the call past the cleanup bound.
    import sys
    import time

    from spirrow_mindwire.naysayer.repo_read import CLEANUP_S, GIT_TIMEOUT_EXIT, run_bounded

    child = "import time; time.sleep(30)"
    prog = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
        "time.sleep(30)\n"
    )
    t0 = time.monotonic()
    out = run_bounded([sys.executable, "-c", prog], os.environ, 1.0)
    assert out.returncode == GIT_TIMEOUT_EXIT
    assert time.monotonic() - t0 < 1.0 + CLEANUP_S + 5


def test_surviving_writer_is_not_captured_after_return() -> None:
    # PR round 3 Obj-1: a descendant that escapes the kill and keeps writing the inherited
    # stdout is not captured after the timeout, and the reader threads stop within the bound.
    import sys
    import threading
    import time

    from spirrow_mindwire.naysayer.repo_read import (
        CLEANUP_S,
        GIT_TIMEOUT_EXIT,
        READER_THREAD_NAME,
        run_bounded,
    )

    child = (
        "import sys, time\n"
        "end = time.time() + 20\n"
        "while time.time() < end:\n"
        "    sys.stdout.buffer.write(b'y' * 4096); sys.stdout.flush()\n"
    )
    prog = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
        "time.sleep(30)\n"
    )

    def readers() -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name == READER_THREAD_NAME]

    assert readers() == []
    t0 = time.monotonic()
    out = run_bounded([sys.executable, "-c", prog], os.environ, 1.0)
    assert out.returncode == GIT_TIMEOUT_EXIT
    assert out.stdout == b""
    assert time.monotonic() - t0 < 1.0 + CLEANUP_S + 5
    # The readers were cancelled, not left draining the writer: every run_bounded reader
    # thread alive after the call (only this call's, as no other run_bounded runs in this
    # test process concurrently) terminates within a bound, joined directly.
    for t in readers():
        t.join(CLEANUP_S)
        assert not t.is_alive()


def test_read_failure_after_partial_output_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    # PR round 3 Obj-2: a read error after a partial capture is not EOF; even though the
    # child exits 0, the call reports GIT_CAPTURE_FAILED_EXIT with no output.
    import sys

    from spirrow_mindwire.naysayer import repo_read as rr

    def broken(_f: object) -> object:
        calls = iter([b"partial"])

        def poll() -> bytes | None:
            for c in calls:
                return c
            raise OSError("read failed")

        return poll

    monkeypatch.setattr(rr, "_pipe_poller", broken)
    out = rr.run_bounded([sys.executable, "-c", "print('x' * 10)"], os.environ, 30.0)
    assert out.returncode == rr.GIT_CAPTURE_FAILED_EXIT
    assert out.stdout == b""


def test_unexpected_reader_exception_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    # PR round 4 Obj-2: an exception outside OSError/ValueError (a MemoryError growing the
    # buffer, a bug) after a partial capture is a capture failure, even when the child exits 0.
    import sys

    from spirrow_mindwire.naysayer import repo_read as rr

    def broken(_f: object) -> object:
        calls = iter([b"partial"])

        def poll() -> bytes | None:
            for c in calls:
                return c
            raise RuntimeError("reader bug")

        return poll

    monkeypatch.setattr(rr, "_pipe_poller", broken)
    out = rr.run_bounded([sys.executable, "-c", "print('x' * 10)"], os.environ, 30.0)
    assert out.returncode == rr.GIT_CAPTURE_FAILED_EXIT
    assert out.stdout == b""


def test_posix_poller_reads_a_descriptor_above_fd_setsize() -> None:
    # PR round 4 Obj-1: select() refuses fd >= FD_SETSIZE (1024); the poller must not.
    import sys

    if sys.platform == "win32":
        pytest.skip("POSIX descriptor limits")
    import fcntl
    import resource

    from spirrow_mindwire.naysayer.repo_read import _pipe_poller

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

    target = 1500
    room = target + 256
    if soft < room:
        if hard != resource.RLIM_INFINITY and hard < room:
            pytest.skip("hard descriptor limit too low")
        resource.setrlimit(resource.RLIMIT_NOFILE, (room, hard))
    r, w = os.pipe()
    high = -1
    try:
        # F_DUPFD takes the lowest *unused* descriptor >= target, so no descriptor the
        # process already owns is touched; only r, w and high (all ours) are closed below.
        high = fcntl.fcntl(r, fcntl.F_DUPFD, target)
        assert high >= target
        with os.fdopen(high, "rb", buffering=0, closefd=False) as f:
            poll = _pipe_poller(f)
            assert poll() is None
            os.write(w, b"hello")
            assert poll() == b"hello"
            os.close(w)
            w = -1
            assert poll() == b""
    finally:
        for fd in (high, r, w):
            if fd >= 0:
                os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
