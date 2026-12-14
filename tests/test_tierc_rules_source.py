"""``decider.rules_source`` — 六ヶ条を Magickit → spirrow-docs の clone の順に読む
(T-tierc-rules-source-in-spirrow-docs PR-B1、Bohr msg-11809)。

本物の git を使う: tmp に bare remote と ``--no-checkout`` の clone を作る。
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.rules_source import (
    DEFAULT_DOCS_PATH,
    DOCS_REF,
    TierCRulesSource,
    TierCRulesSourceError,
    validate_magickit_payload,
)

RULES_V1 = (
    '[[rule]]\nid = "rule_1"\ntext = "お金がかかる"\n\n'
    '[[rule]]\nid = "rule_2"\ntext = "目標が変わる"\n'
).encode()
RULES_V2 = RULES_V1 + '\n[[rule]]\nid = "rule_3"\ntext = "取り戻せない"\n'.encode()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, check=True, text=True
    )
    return proc.stdout.strip()


class Docs:
    """作業用 repo (``work``) → bare remote (``remote``) → ``--no-checkout`` clone (``clone``)。"""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.remote = tmp / "remote.git"
        self.work = tmp / "work"
        self.clone = tmp / "spirrow-docs-ro"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(self.remote)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "init", "-b", "main", str(self.work)], check=True, capture_output=True
        )
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid")):
            _git(self.work, "config", k, v)
        _git(self.work, "config", "core.autocrlf", "false")
        _git(self.work, "remote", "add", "origin", str(self.remote))

    def publish(self, data: bytes, msg: str = "rules") -> str:
        target = self.work / DEFAULT_DOCS_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", msg)
        _git(self.work, "push", "-q", "origin", "main")
        return _git(self.work, "rev-parse", "HEAD")

    def make_clone(self) -> None:
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", str(self.remote), str(self.clone)],
            check=True,
            capture_output=True,
        )

    def clone_state(self) -> tuple[str, str, list[str]]:
        head = _git(self.clone, "rev-parse", "HEAD")
        index = _git(self.clone, "ls-files")
        tree = sorted(p.name for p in self.clone.iterdir() if p.name != ".git")
        return head, index, tree


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _payload(data: bytes, commit: str, **over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "commit_sha": commit,
        "sha256": hashlib.sha256(data).hexdigest(),
        "path": DEFAULT_DOCS_PATH,
        "content": data.decode("utf-8"),
    }
    out.update(over)
    return out


def _down() -> Mapping[str, Any]:
    raise ConnectionError("magickit unreachable")


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path)
    d.publish(RULES_V1)
    d.make_clone()
    return d


class TestMagickitFirst:
    """T1: Magickit から読めたら via=magickit、commit と sha が記録される。"""

    def test_magickit_ok(self, docs: Docs) -> None:
        commit = _git(docs.work, "rev-parse", "HEAD")
        src = TierCRulesSource(clone=docs.clone, magickit=lambda: _payload(RULES_V1, commit))
        got = src.load()
        assert got.via == "magickit"
        assert got.commit == commit
        assert got.sha256 == hashlib.sha256(RULES_V1).hexdigest()
        assert got.note is None
        fields = got.log_fields()
        assert fields["rules_via"] == "magickit"
        assert fields["rules_commit"] == commit
        assert "rules_note" not in fields


class TestCloneFallback:
    def test_magickit_down_reads_clone_without_touching_worktree(self, docs: Docs) -> None:
        """T2: Magickit が落ちていたら clone の fetch に進み、
        HEAD・index・作業ツリーが変わらない。"""
        before = docs.clone_state()
        new_commit = docs.publish(RULES_V2, "v2")
        src = TierCRulesSource(clone=docs.clone, magickit=_down)
        got = src.load()
        assert got.via == "clone"
        assert got.commit == new_commit  # fetch された
        assert got.rules.raw == RULES_V2
        assert "ConnectionError" in (src.last_magickit_error or "")
        assert docs.clone_state() == before

    def test_no_magickit_configured_reads_clone(self, docs: Docs) -> None:
        got = TierCRulesSource(clone=docs.clone).load()
        assert got.via == "clone"
        assert got.rules.raw == RULES_V1

    def test_fetch_failure_reads_stale_with_note(self, docs: Docs) -> None:
        """T3: fetch に失敗すると clone-stale で読み、
        「fetch 失敗、コミット <sha> で判定」が出る。"""
        old = _git(docs.clone, "rev-parse", DOCS_REF)
        docs.publish(RULES_V2, "v2")
        _git(docs.clone, "remote", "set-url", "origin", str(docs.tmp / "gone.git"))
        clock = Clock()
        src = TierCRulesSource(clone=docs.clone, magickit=_down, monotonic=clock)
        got = src.load()
        assert got.via == "clone-stale"
        assert got.commit == old
        assert got.rules.raw == RULES_V1
        assert got.note is not None
        assert got.note.startswith(f"fetch 失敗、コミット {old} で判定 (")
        assert got.log_fields()["rules_note"] == got.note
        # 抑制期間中も stale のまま (fetch は試さない)。
        clock.t += 10
        assert src.load().via == "clone-stale"
        # 回復後、間隔が過ぎて fetch が成功すれば clone に戻る。
        _git(docs.clone, "remote", "set-url", "origin", str(docs.remote))
        clock.t += 300
        again = src.load()
        assert again.via == "clone"
        assert again.rules.raw == RULES_V2

    def test_fetch_is_rate_limited(self, docs: Docs) -> None:
        clock = Clock()
        src = TierCRulesSource(clone=docs.clone, monotonic=clock)
        assert src.load().rules.raw == RULES_V1
        docs.publish(RULES_V2, "v2")
        clock.t += 299
        assert src.load().rules.raw == RULES_V1
        clock.t += 1
        assert src.load().rules.raw == RULES_V2

    def test_reader_without_fetch_does_not_fetch(self, docs: Docs) -> None:
        docs.publish(RULES_V2, "v2")
        got = TierCRulesSource(clone=docs.clone, allow_fetch=False).load()
        assert got.via == "clone"
        assert got.rules.raw == RULES_V1

    def test_broken_main_raises_no_old_version_kept(self, docs: Docs) -> None:
        """Obj-1-3 cut: 壊れた main では旧版を返さず、例外を投げる。"""
        src = TierCRulesSource(clone=docs.clone)
        assert src.load().rules.raw == RULES_V1
        docs.publish(b"not = [valid", "broken")
        clock = Clock()
        src2 = TierCRulesSource(clone=docs.clone, monotonic=clock)
        with pytest.raises(TierCRulesSourceError):
            src2.load()

    def test_missing_file_on_main_raises(self, tmp_path: Path) -> None:
        d = Docs(tmp_path)
        (d.work / "README.md").write_text("x")
        _git(d.work, "add", "-A")
        _git(d.work, "commit", "-q", "-m", "init")
        _git(d.work, "push", "-q", "origin", "main")
        d.make_clone()
        with pytest.raises(TierCRulesSourceError):
            TierCRulesSource(clone=d.clone).load()


class TestCheckClone:
    """T4 (B1 範囲): clone が無いと起動条件の確認が失敗する — Magickit が正常でも。"""

    def test_missing_dir(self, tmp_path: Path) -> None:
        src = TierCRulesSource(clone=tmp_path / "nope")
        with pytest.raises(TierCRulesSourceError, match="does not exist"):
            src.check_clone()

    def test_plain_dir_inside_other_repo_is_rejected(self, docs: Docs) -> None:
        inner = docs.work / "sub"
        inner.mkdir()
        with pytest.raises(TierCRulesSourceError):
            TierCRulesSource(clone=inner).check_clone()

    def test_clone_without_origin_main(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        subprocess.run(["git", "init", "-q", str(empty)], check=True)
        with pytest.raises(TierCRulesSourceError, match="not usable"):
            TierCRulesSource(clone=empty).check_clone()

    def test_ok_returns_commit(self, docs: Docs) -> None:
        commit = _git(docs.work, "rev-parse", "HEAD")
        assert TierCRulesSource(clone=docs.clone).check_clone() == commit


class TestMagickitValidation:
    """T5 / T13: 不正な応答は採用せず clone に進む。"""

    @pytest.mark.parametrize(
        "over",
        [
            {"commit_sha": None},
            {"commit_sha": "abc1234"},
            {"path": "spirrow-mindwire/spec/other.toml"},
            {"sha256": "0" * 64},
            {"content": "not = [valid"},
        ],
        ids=["commit-missing", "commit-short", "other-path", "hash-mismatch", "parse-fail"],
    )
    def test_bad_payload_falls_back_to_clone(self, docs: Docs, over: dict[str, Any]) -> None:
        commit = _git(docs.work, "rev-parse", "HEAD")
        bad = _payload(RULES_V1, commit, **over)
        if "content" in over and "sha256" not in over:
            bad["sha256"] = hashlib.sha256(over["content"].encode()).hexdigest()
        src = TierCRulesSource(clone=docs.clone, magickit=lambda: bad)
        got = src.load()
        assert got.via == "clone"
        assert src.last_magickit_error

    def test_unpaired_surrogate_content_falls_back_to_clone(self, docs: Docs) -> None:
        """JSON から来うる対になっていないサロゲートで load() が落ちず clone に進む。"""
        commit = _git(docs.work, "rev-parse", "HEAD")
        bad = _payload(RULES_V1, commit)
        bad["content"] = "\ud800"
        reason = validate_magickit_payload(bad, docs_path=DEFAULT_DOCS_PATH)
        assert isinstance(reason, str) and "UTF-8" in reason
        src = TierCRulesSource(clone=docs.clone, magickit=lambda: bad)
        got = src.load()
        assert got.via == "clone"
        assert src.last_magickit_error and "UTF-8" in src.last_magickit_error

    def test_missing_commit_key_rejected(self) -> None:
        p = _payload(RULES_V1, "a" * 40)
        del p["commit_sha"]
        assert isinstance(validate_magickit_payload(p, docs_path=DEFAULT_DOCS_PATH), str)

    def test_not_an_object(self) -> None:
        assert isinstance(validate_magickit_payload([], docs_path=DEFAULT_DOCS_PATH), str)

    def test_uppercase_sha_rejected(self) -> None:
        p = _payload(RULES_V1, "A" * 40)
        assert isinstance(validate_magickit_payload(p, docs_path=DEFAULT_DOCS_PATH), str)


class TestSameBlobSameHash:
    """T8: 同じ blob なら Magickit 経路と clone 経路で rules_sha256 が一致する。"""

    def test_hash_matches_across_routes(self, docs: Docs) -> None:
        commit = _git(docs.work, "rev-parse", "HEAD")
        via_m = TierCRulesSource(
            clone=docs.clone, magickit=lambda: _payload(RULES_V1, commit)
        ).load()
        via_c = TierCRulesSource(clone=docs.clone).load()
        assert (via_m.via, via_c.via) == ("magickit", "clone")
        assert via_m.sha256 == via_c.sha256 == hashlib.sha256(RULES_V1).hexdigest()
        assert via_m.commit == via_c.commit == commit
        blob = _git(docs.clone, "rev-parse", f"{commit}:{DEFAULT_DOCS_PATH}")
        assert (
            via_c.rules.raw
            == subprocess.run(
                ["git", "-C", str(docs.clone), "cat-file", "blob", blob],
                capture_output=True,
                check=True,
            ).stdout
        )


class _RacingSource(TierCRulesSource):
    """rev-parse の直後に origin/main を別コミットへ動かす (別プロセスの fetch の代わり)。"""

    move_to: str = ""

    def _git(self, *args: str) -> bytes:
        out = super()._git(*args)
        if args[0] == "rev-parse" and args[-1].startswith(DOCS_REF) and self.move_to:
            super()._git("update-ref", DOCS_REF, self.move_to)
            self.move_to = ""
        return out


class TestCommitBodyRace:
    """T10: rev-parse と show の間に ref が動いても commit と本文は同じ版から出る。"""

    def test_ref_moves_between_rev_parse_and_show(self, docs: Docs) -> None:
        v1 = _git(docs.clone, "rev-parse", DOCS_REF)
        v2 = docs.publish(RULES_V2, "v2")
        _git(docs.clone, "fetch", "-q", "origin")
        _git(docs.clone, "update-ref", DOCS_REF, v1)
        src = _RacingSource(clone=docs.clone, allow_fetch=False)
        src.move_to = v2
        got = src.load()
        assert got.commit == v1
        assert got.rules.raw == RULES_V1
        assert _git(docs.clone, "rev-parse", DOCS_REF) == v2
