"""settled_close's provenance line and its in-memory protection probe.

T-settled-close-provenance-probe-log: the brief is Fermi msg-11088 (tests 1-9), the design is Bohr
msg-11110 (D-1..D-4, T-10, T-11) with msg-11112 (Obj-1-2: the injected judge changes input 1
only) and msg-11114 (T-12: the porcelain v1 -z table). Test numbers below are those messages'.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from spirrow_mindwire.settled_close import __main__ as cli
from spirrow_mindwire.settled_close.classify import (
    HUMAN_INDEPENDENCE_CLASS,
    HUMAN_OWNER_ROLES,
    OwnerKind,
    is_human_name,
)
from spirrow_mindwire.settled_close.runner import OwnerLookup

classify_module = importlib.import_module("spirrow_mindwire.settled_close.classify")
_REPO = Path(__file__).resolve().parents[1]
_P = "spirrow-mindwire"
_PO_OWNER = "po-owner"
_PO_RECORD = {"allowed_roles": ["product_owner"], "independence_class": "main-chain"}


def _provenance_lines(out: str) -> list[dict[str, Any]]:
    lines = [ln for ln in out.splitlines() if ln.startswith(cli.PROVENANCE_PREFIX)]
    return [json.loads(ln[len(cli.PROVENANCE_PREFIX) :]) for ln in lines]


def _only_provenance(out: str) -> dict[str, Any]:
    found = _provenance_lines(out)
    assert len(found) == 1, out
    return found[0]


# --- the probe inputs ---------------------------------------------------------------------------


def test_the_probe_names_are_what_is_human_name_says() -> None:
    # msg-11088 item 4: inputs 4 and 5's names are checked against the running is_human_name.
    assert is_human_name(cli.PROBE_HUMAN_OWNER) is True
    assert is_human_name(cli.PROBE_AGENT_OWNER) is False
    assert cli.PROBE_AGENT_CLASS != HUMAN_INDEPENDENCE_CLASS


def test_each_probe_input_makes_exactly_one_protection_key_true() -> None:
    keys: dict[str, list[str]] = {}
    for key, owner, roles, independence_class in cli.PROBE_INPUTS:
        hits = []
        if is_human_name(owner):
            hits.append("name")
        hits += [f"role:{r}" for r in roles if r in HUMAN_OWNER_ROLES]
        if independence_class == HUMAN_INDEPENDENCE_CLASS:
            hits.append("class")
        keys[key] = hits
    assert keys == {
        "1": ["role:product_owner"],
        "2": ["role:human"],
        "3": ["class"],
        "4": ["name"],
        "5": [],
    }


def test_the_current_judge_answers_the_expected_probe() -> None:
    assert cli.run_probe(classify_module.is_protected_owner) == cli.PROBE_EXPECTED


# --- tests 1-3 (+ the on-disk half of 6'): a real import from another checkout ------------------


def _git(cwd: Path, *argv: str) -> str:
    done = subprocess.run(
        ["git", *argv], cwd=cwd, capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout.strip()


@pytest.fixture
def other_checkout(tmp_path: Path) -> Path:
    """A throwaway git checkout holding a copy of this package under ``src/``."""
    co = tmp_path / "co"
    shutil.copytree(
        _REPO / "src" / "spirrow_mindwire",
        co / "src" / "spirrow_mindwire",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    # The repository's own ignore rules, so the __pycache__ an import writes is not "dirty".
    shutil.copyfile(_REPO / ".gitignore", co / ".gitignore")
    _git(co, "init", "-q")
    _git(co, "config", "core.autocrlf", "false")
    _git(co, "config", "user.name", "probe-test")
    _git(co, "config", "user.email", "probe-test@example.invalid")
    _git(co, "add", "-A")
    _git(co, "commit", "-q", "-m", "copy")
    return co


_DISABLED_TICK = (
    "import sys\n"
    "from spirrow_mindwire.settled_close.__main__ import main\n"
    "{before}"
    "sys.exit(main(['--tick', '--projects', 'p']))\n"
)


def _run_from(co: Path, before: str = "") -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(co / "src")
    env.pop("PYTHONSAFEPATH", None)
    return subprocess.run(
        [sys.executable, "-c", _DISABLED_TICK.format(before=before)],
        cwd=co,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_1_values_match_the_checkout_and_its_head(other_checkout: Path) -> None:
    done = _run_from(other_checkout)
    assert done.returncode == 0, done.stderr
    first = done.stdout.splitlines()[0]
    assert json.loads(first) == {"phase": "settled_close", "enabled": False, "close_calls": 0}
    record = _only_provenance(done.stdout)
    assert record["checkout"] == str(other_checkout.resolve())
    assert record["head"] == _git(other_checkout, "rev-parse", "HEAD")
    assert record["src_dirty"] is False
    assert record["exe"] == sys.executable
    assert record["probe"] == cli.PROBE_EXPECTED
    assert set(record) == {"probe", "module", "pkg", "checkout", "exe", "head", "src_dirty"}


def test_2_module_pkg_and_checkout_name_the_checkout_imported_from(other_checkout: Path) -> None:
    record = _only_provenance(_run_from(other_checkout).stdout)
    pkg_dir = (other_checkout / "src" / "spirrow_mindwire").resolve()
    assert record["module"] == str(pkg_dir / "settled_close" / "__init__.py")
    assert record["pkg"] == str(pkg_dir / "__init__.py")
    assert record["checkout"] == str(other_checkout.resolve())
    assert not record["pkg"].startswith(str(_REPO / "src"))


def test_3_a_change_under_src_is_dirty(other_checkout: Path) -> None:
    target = other_checkout / "src" / "spirrow_mindwire" / "settled_close" / "config.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    assert _only_provenance(_run_from(other_checkout).stdout)["src_dirty"] is True


def test_3b_an_untracked_src_file_is_dirty_whatever_the_config(other_checkout: Path) -> None:
    # PR-gate round 1: with status.showUntrackedFiles=no a plain porcelain query prints nothing
    # for an untracked file, which would read as clean. The query must still see it.
    _git(other_checkout, "config", "status.showUntrackedFiles", "no")
    extra = other_checkout / "src" / "spirrow_mindwire" / "settled_close" / "shadow.py"
    extra.write_text("# untracked" + chr(10), encoding="utf-8")
    assert _git(other_checkout, "status", "--porcelain=v1", "--", "src") == ""
    assert _only_provenance(_run_from(other_checkout).stdout)["src_dirty"] is True


def test_6_the_probe_reports_memory_not_the_file_on_disk(other_checkout: Path) -> None:
    # After import, classify.py on disk is rewritten so that nothing is protected. The process
    # already holds the real judge, and the probe must report that one.
    classify_py = other_checkout / "src" / "spirrow_mindwire" / "settled_close" / "classify.py"
    rewrite = (
        f"from pathlib import Path\n"
        f"p = Path({str(classify_py)!r})\n"
        "p.write_text(p.read_text(encoding='utf-8') + "
        "'\\ndef is_protected_owner(owner, identity):\\n    return False\\n', encoding='utf-8')\n"
    )
    done = _run_from(other_checkout, before=rewrite)
    assert "return False" in classify_py.read_text(encoding="utf-8")
    record = _only_provenance(done.stdout)
    assert record["probe"] == cli.PROBE_EXPECTED
    assert record["src_dirty"] is True


# --- tests 4, 5: git that fails is "unknown", never false ---------------------------------------


@pytest.fixture
def fake_checkout(tmp_path: Path) -> tuple[Path, Path]:
    co = tmp_path / "fake"
    (co / ".git").mkdir(parents=True)
    pkg = co / "src" / "spirrow_mindwire" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    pkg.write_text("", encoding="utf-8")
    return co, pkg


def _build(pkg: Path) -> dict[str, Any]:
    return cli.build_provenance(
        classify_module.is_protected_owner,
        module_file=str(pkg.parent / "settled_close" / "__init__.py"),
        pkg_file=str(pkg),
        exe="python",
    )


@pytest.mark.parametrize("stdout", [b"", b"0" * 40 + b"\n"])
def test_4_a_non_zero_git_exit_is_unknown(
    stdout: bytes, fake_checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 128, stdout=stdout, stderr=b"fatal")

    monkeypatch.setattr(subprocess, "run", failing)
    co, pkg = fake_checkout
    record = _build(pkg)
    assert record["checkout"] == str(co.resolve())
    assert record["head"] == "unknown"
    assert record["src_dirty"] == "unknown"
    assert record["src_dirty"] is not False


@pytest.mark.parametrize(
    "exc", [FileNotFoundError("git"), subprocess.TimeoutExpired(["git"], 5), PermissionError()]
)
def test_5_git_missing_or_hung_is_unknown_and_the_run_goes_on(
    exc: BaseException,
    fake_checkout: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def missing(*_a: Any, **_kw: Any) -> Any:
        raise exc

    monkeypatch.setattr(subprocess, "run", missing)
    _co, pkg = fake_checkout
    record = _build(pkg)
    assert (record["head"], record["src_dirty"]) == ("unknown", "unknown")
    # The real run, with git unavailable, still returns its own exit code and its report.
    assert cli.main(["--tick", "--projects", _P]) == 0
    out = capsys.readouterr().out
    assert json.loads(out.splitlines()[0])["enabled"] is False
    live = _only_provenance(out)
    assert (live["head"], live["src_dirty"]) == ("unknown", "unknown")


def test_no_git_directory_above_the_package_is_unknown(tmp_path: Path) -> None:
    pkg = tmp_path / "nogit" / "spirrow_mindwire" / "__init__.py"
    if cli.find_checkout(pkg) is not None:
        pytest.skip("the temp directory sits inside a git checkout on this host")
    record = _build(pkg)
    assert (record["checkout"], record["head"], record["src_dirty"]) == ("unknown",) * 3


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (None, "unknown"),
        (b"", "unknown"),
        (b"abc\n", "unknown"),
        (b"0" * 40, "0" * 40),
        (b"a" * 40 + b"\n", "a" * 40),
        (b"A" * 40 + b"\n", "unknown"),
        (b"a" * 40 + b"\n" + b"b" * 40 + b"\n", "unknown"),
    ],
)
def test_head_is_one_40_hex_line_or_unknown(stdout: bytes | None, expected: str) -> None:
    assert cli.parse_head(stdout) == expected


# --- T-12: porcelain v1 -z ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (b"", False),
        (b"   \n", "unknown"),
        (b"garbage", "unknown"),
        (b"?M src/x.py\0", "unknown"),
        (b" M src/x.py\0", True),
        (b"R  src/new.py\0src/old.py\0", True),
        (b"R  src/new.py\0", "unknown"),
        (b" M src/x.py\0garbage\0", "unknown"),
        (b" M src/x.py", "unknown"),
        # Beyond msg-11114's nine: git failed, an empty record, a status-only record.
        (None, "unknown"),
        (b"\0", "unknown"),
        (b" M \0", "unknown"),
        (b"?? src/new.py\0UU src/both.py\0", True),
    ],
)
def test_12_src_dirty_reads_porcelain_v1_z_or_says_unknown(
    stdout: bytes | None, expected: bool | str
) -> None:
    assert cli.parse_src_dirty(stdout) == expected


# --- the pass and the probe: one judge ----------------------------------------------------------


class _Room:
    """One open thread whose head is a settled proposer done, owned by a product_owner."""

    def __init__(self) -> None:
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        self.head = {
            "msg_id": "msg-1",
            "content": "Settled.\n\nSTOP: done",
            "disposition": {"kind": "done"},
            "role": "proposer",
            "next_participant": None,
            "timestamp": old,
            "author": "Bohr",
        }

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_list_threads":
            items = [{"thread_id": "T-po"}] if arguments.get("offset", 0) == 0 else []
            return {"items": items, "total": 1}
        if name == "chatroom_get_thread":
            return {"thread": {"owner": _PO_OWNER, "tags": []}, "messages": [self.head]}
        if name == "get_identity":
            if arguments["identity_name"] == _PO_OWNER:
                return {"status": "found", "identity": dict(_PO_RECORD)}
            return {"status": "not_found"}
        raise AssertionError(name)


def _dry_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    monkeypatch.setattr(cli, "StreamableHttpChatroomMcp", lambda _url: _Room())
    roster = SimpleNamespace(conductor=SimpleNamespace(roster={"Bohr": "proposer"}))
    monkeypatch.setattr(cli, "load_settings", lambda: roster)
    code = cli.main(["--dry-run", "--projects", _P])
    out = capsys.readouterr().out
    return code, json.loads(out.splitlines()[0]), _only_provenance(out)


def _owner_pending(report: Mapping[str, Any]) -> list[str]:
    return [r["reason"] for r in report.get("threads", {}).get("owner-pending", [])]


def test_the_real_judge_protects_the_product_owner_in_the_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, record = _dry_run(monkeypatch, capsys)
    assert code == 0
    assert _owner_pending(report) == ["owner_human"]
    assert record["probe"] == cli.PROBE_EXPECTED


def _drop_input_1(real: Callable[[str, Any], bool]) -> Callable[[str, Any], bool]:
    """msg-11112 Obj-1-2: changes input 1 (product_owner only) and nothing else."""

    def injected(owner: str, identity: Any) -> bool:
        if (
            identity is not None
            and identity.get("allowed_roles") == ["product_owner"]
            and identity.get("independence_class") != "human"
            and not is_human_name(owner)
        ):
            return False
        return real(owner, identity)

    return injected


def test_6_a_patched_module_attribute_reaches_both_the_pass_and_the_probe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Patched on the module attribute, before main() takes it (msg-11088 test 6').
    real = classify_module.is_protected_owner
    monkeypatch.setattr(classify_module, "is_protected_owner", _drop_input_1(real))
    code, report, record = _dry_run(monkeypatch, capsys)
    assert code == 0
    assert record["probe"] == {"1": False, "2": True, "3": True, "4": True, "5": False}
    # The pass, under the same judge, no longer protects the product_owner owner.
    assert _owner_pending(report) == []
    assert [r["owner"] for r in report["threads"]["would_close"]] == [_PO_OWNER]


def test_the_pass_and_the_probe_call_the_same_judge_object(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # msg-11088 test 9: one recording wrapper on the module attribute sees both callers.
    real: Callable[[str, Any], bool] = classify_module.is_protected_owner
    calls: list[tuple[str, Any]] = []

    def recording(owner: str, identity: Any) -> bool:
        calls.append((owner, None if identity is None else dict(identity)))
        return real(owner, identity)

    monkeypatch.setattr(classify_module, "is_protected_owner", recording)
    code, report, record = _dry_run(monkeypatch, capsys)
    assert code == 0 and _owner_pending(report) == ["owner_human"]
    from_pass = [c for c in calls if c[0] == _PO_OWNER]
    from_probe = [c for c in calls if c[0] != _PO_OWNER]
    # The pass: the name check before the lookup, then the record after it.
    assert from_pass == [(_PO_OWNER, None), (_PO_OWNER, _PO_RECORD)]
    assert [c[0] for c in from_probe] == [owner for _k, owner, _r, _c in cli.PROBE_INPUTS]
    assert record["probe"] == cli.PROBE_EXPECTED


# --- tests 7, 8 and the never-raises rule -------------------------------------------------------


def test_7_a_newline_in_a_value_still_makes_one_json_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "executable", "C:/py\nthon\r\n.exe")
    assert cli.main(["--tick", "--projects", _P]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and lines[1].startswith(cli.PROVENANCE_PREFIX)
    assert json.loads(lines[1][len(cli.PROVENANCE_PREFIX) :])["exe"] == "C:/py\nthon\r\n.exe"
    assert lines[1].isascii()


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["--tick", "--projects", _P], 0), (["--tick", "--sweep-config", "__missing__.json"], 1)],
)
def test_8_a_raising_judge_is_error_and_the_exit_code_is_unchanged(
    argv: list[str],
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(_owner: str, _identity: Any) -> bool:
        raise RuntimeError("judge broke")

    monkeypatch.setattr(classify_module, "is_protected_owner", boom)
    assert cli.main(argv) == code
    assert _only_provenance(capsys.readouterr().out)["probe"] == dict.fromkeys("12345", "error")


def test_a_failing_provenance_build_leaves_the_exit_code_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("provenance broke")

    monkeypatch.setattr(cli, "build_provenance", boom)
    assert cli.main(["--tick", "--projects", _P]) == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1 and _provenance_lines(out) == []


def test_the_line_is_printed_even_when_the_run_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def crash(*_a: Any, **_k: Any) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run", crash)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--tick", "--projects", _P])
    assert _only_provenance(capsys.readouterr().out)["probe"] == cli.PROBE_EXPECTED


# --- T-10: the extracted judge is the old branch -------------------------------------------------


def _old_kind(owner: str, record: Any) -> OwnerKind:
    """runner.OwnerLookup before this change (main ce428f6a, runner.py:73-107), one record."""
    if not owner.strip():
        return OwnerKind.MISSING
    if is_human_name(owner):
        return OwnerKind.HUMAN
    if record is None:
        return OwnerKind.UNRESOLVED
    identity = record
    roles = identity.get("allowed_roles") if isinstance(identity, dict) else None
    if not isinstance(roles, list):
        return OwnerKind.UNAVAILABLE
    if not HUMAN_OWNER_ROLES.isdisjoint(roles):
        return OwnerKind.HUMAN
    if identity.get("independence_class") == HUMAN_INDEPENDENCE_CLASS:
        return OwnerKind.HUMAN
    return OwnerKind.AGENT


class _Store:
    def __init__(self, owner: str, record: Any) -> None:
        self.owner, self.record = owner, record

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == "get_identity"
        if self.record is None or arguments["identity_name"] != self.owner:
            return {"status": "not_found"}
        return {"status": "found", "identity": self.record}


_MISSING = object()
_ROLES: list[Any] = ["x", None, _MISSING, [], ["human"], ["product_owner"], ["proposer"]]
_CLASSES: list[Any] = ["human", "main-chain", _MISSING]


def _records() -> list[Any]:
    out: list[Any] = [None, "not-a-dict", ["also", "not"]]
    for roles in _ROLES:
        for cls in _CLASSES:
            rec: dict[str, Any] = {}
            if roles is not _MISSING:
                rec["allowed_roles"] = roles
            if cls is not _MISSING:
                rec["independence_class"] = cls
            out.append(rec)
    return out


@pytest.mark.parametrize("owner", ["Bohr", "human", "Human", "  "])
@pytest.mark.parametrize("record", _records())
def test_10_the_new_lookup_answers_what_the_old_branch_did(owner: str, record: Any) -> None:
    new = asyncio.run(
        OwnerLookup(_Store(owner, record), protected=classify_module.is_protected_owner).kind(owner)
    )
    assert new is _old_kind(owner, record)
