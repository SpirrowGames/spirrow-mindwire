"""六ヶ条の読み込み経路 — Magickit → spirrow-docs の clone (T-tierc-rules-source-in-spirrow-docs)。

正本は spirrow-docs の ``main`` (Fermi msg-11806 D-1)。この module はそれを読む口だけを持ち、
Conductor にはまだ配線しない (PR-B1。配線・tick ごとの再読み込み・ローカルファイルの廃止は
PR-B2、Bohr msg-11809 §7)。

読む順 (msg-11806 D-4、Bohr msg-11809 §3):

1. **Magickit** — 本文と版を一体で返す応答 ``{commit_sha, sha256, path, content}`` だけを使う
   (Obj-1-5 cut: 版だけの API は使わない)。次の 4 つを**すべて**満たさないと採用せず、2 に進む:
   ``commit_sha`` が 40 桁の 16 進数、``path`` が ``docs_path`` と完全一致、
   ``sha256(content.encode("utf-8"))`` が ``sha256`` と一致、parse に成功。
   pin: ``tests/test_tierc_rules_source.py::TestMagickitValidation``。
2. **clone** — ``git fetch`` (``fetch_min_interval_s`` の間隔が過ぎたときだけ) のあと
   ``git rev-parse origin/main^{commit}`` で完全 SHA を得て、**その SHA** で
   ``git show <sha>:<path>`` を読む (Obj-1-1 min)。commit と本文は必ず同じ版から出る。
   pin: ``tests/test_tierc_rules_source.py::TestCommitBodyRace``。
   checkout も作業ツリーへの書き込みもしない。
   pin: ``tests/test_tierc_rules_source.py::TestCloneFallback::``
   ``test_magickit_down_reads_clone_without_touching_worktree``。
3. **clone-stale** — 最後の fetch が失敗していれば、fetch 済みの ``origin/main`` を読み、
   ``note="fetch 失敗、コミット <sha> で判定 (<err>)"`` を付ける。次に fetch が成功するまで続く。
   pin: ``tests/test_tierc_rules_source.py::TestCloneFallback::``
   ``test_fetch_failure_reads_stale_with_note``。
4. **clone が無い** — :meth:`TierCRulesSource.check_clone` が :class:`TierCRulesSourceError`。
   起動時は Magickit から読めても必ず呼ぶ (予備経路の実在を起動条件にする、§3-4)。
   pin: ``tests/test_tierc_rules_source.py::TestCheckClone``。

``rules_sha256`` はどの経路でも「そのコミットの blob のバイト列」の sha256 (§2)。Magickit 経路では
``content.encode("utf-8")``、clone 経路では ``git show`` の出力そのもの。
pin: ``tests/test_tierc_rules_source.py::TestSameBlobSameHash``。

この module はメモリ上の旧版を持たない (Obj-1-3 cut)。:meth:`TierCRulesSource.load` が有効な版を
返せないときは :class:`TierCRulesSourceError` を投げ、判定を飛ばすのは呼び出し側 (PR-B2) の責務。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from spirrow_mindwire.decider.questions import TierCRules, TierCRulesError, parse_tierc_rules

DEFAULT_DOCS_PATH = "docs/platform/tierc_rules.toml"
"""spirrow-docs 内の正本のパス (Bohr msg-11809 Obj-1-7、msg-12211 §2 で変更)。"""

DEFAULT_CLONE_DIRNAME = "spirrow-docs-ro"
"""``<data_dir>`` 直下の既定の clone 名 (``git clone --no-checkout`` で作る、§3)。"""

DEFAULT_FETCH_MIN_INTERVAL_S = 300.0
GIT_TIMEOUT_S = 30.0

DOCS_REF = "refs/remotes/origin/main"
"""読む ref。設定では変えられない (§3)。"""
_FETCH_REFSPEC = "+refs/heads/main:refs/remotes/origin/main"

RulesVia = Literal["magickit", "clone", "clone-stale"]

_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


class RulesSourceLike(Protocol):
    """What the Decider needs from a source: the startup clone check, one load per judgement,
    and why Magickit was not used on the last load. :class:`TierCRulesSource` is the live one."""

    last_magickit_error: str | None

    def check_clone(self) -> str: ...

    def load(self) -> LoadedRules: ...


class TierCRulesSourceError(RuntimeError):
    """有効な版を 1 つも得られなかった / clone が無い。"""


@dataclass(frozen=True)
class LoadedRules:
    """1 回の取得結果。immutable で、判定から PUT まで同じものを持ち回る (Obj-1-2)。"""

    rules: TierCRules
    commit: str
    """spirrow-docs のコミット sha (40 桁)。``rules_commit``。"""
    via: RulesVia
    fetched_at: str
    """取得した時刻 (UTC ISO 8601)。``rules_fetched_at``。"""
    note: str | None = None
    """``via=clone-stale`` のときの「fetch 失敗、コミット <sha> で判定 (<err>)」など。"""

    @property
    def sha256(self) -> str:
        return self.rules.sha256

    def log_fields(self) -> dict[str, str]:
        """判定ログ・注記に並べる項目 (Obj-1-4)。"""
        out = {
            "rules_commit": self.commit,
            "rules_sha256": self.rules.sha256,
            "rules_via": self.via,
            "rules_fetched_at": self.fetched_at,
        }
        if self.note is not None:
            out["rules_note"] = self.note
        return out


class MagickitRulesFetcher(Protocol):
    """Magickit の配布口 (spirrow-magickit/T-tierc-rules-served-by-magickit)。

    本文と版の一体応答を返す。届かないときは任意の例外を投げてよい (clone に進む)。"""

    def __call__(self) -> Mapping[str, Any]: ...


MAGICKIT_TOOL = "get_tierc_rules"
"""Magickit's MCP tool for the six articles (spirrow-magickit/T-tierc-rules-served-by-magickit
msg-2473 §2). Same body as ``GET /api/tierc-rules``; reached over the MCP connection mindwire
already uses (``MINDWIRE_MAGICKIT_MCP_URL``), so no new credential or scope is involved."""

MAGICKIT_TIMEOUT_S = 10.0


def magickit_mcp_fetcher(
    caller_factory: Callable[[], Any] | None = None,
    *,
    timeout_s: float = MAGICKIT_TIMEOUT_S,
) -> MagickitRulesFetcher:
    """A :class:`MagickitRulesFetcher` over Magickit's ``get_tierc_rules`` MCP tool.

    Synchronous: it runs its own event loop, so call it off the Conductor's loop (the adapter
    calls :meth:`TierCRulesSource.load` through ``asyncio.to_thread``). Every failure — transport,
    an ``isError`` / error envelope, a timeout — raises, and :meth:`TierCRulesSource.load` treats
    any raise as "Magickit did not answer" and reads the clone.
    pin: ``tests/test_tierc_rules_wiring.py::TestMagickitMcpFetcher``.
    """
    import asyncio

    from spirrow_mindwire.magickit.client import StreamableHttpChatroomMcp, parse_tool_result

    factory: Callable[[], Any] = (
        caller_factory if caller_factory is not None else StreamableHttpChatroomMcp
    )

    def fetch() -> Mapping[str, Any]:
        async def _call() -> Any:
            return await asyncio.wait_for(factory().call_tool(MAGICKIT_TOOL, {}), timeout=timeout_s)

        payload = parse_tool_result(asyncio.run(_call()))
        if not isinstance(payload, Mapping):
            raise TypeError(f"{MAGICKIT_TOOL} returned {type(payload).__name__}")
        return payload

    return fetch


def validate_magickit_payload(payload: Any, *, docs_path: str) -> tuple[TierCRules, str] | str:
    """Magickit の応答を検査する。採用できれば ``(rules, commit)``、できなければ理由の文字列。

    pin: ``tests/test_tierc_rules_source.py::TestMagickitValidation``。
    """
    if not isinstance(payload, Mapping):
        return f"response is not an object ({type(payload).__name__})"
    commit, sha, path, content = (
        payload.get("commit_sha"),
        payload.get("sha256"),
        payload.get("path"),
        payload.get("content"),
    )
    if not isinstance(commit, str) or not _FULL_SHA_RE.fullmatch(commit):
        return f"commit_sha {commit!r} is not a 40-hex sha"
    if path != docs_path:
        return f"path {path!r} != {docs_path!r}"
    if not isinstance(content, str):
        return "content is not a string"
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:  # 対になっていないサロゲート等。拒否して clone へ
        return f"content is not encodable as UTF-8: {exc}"
    actual = hashlib.sha256(data).hexdigest()
    if not isinstance(sha, str) or sha != actual:
        return f"sha256 {sha!r} does not match content ({actual})"
    try:
        rules = parse_tierc_rules(data, source=f"magickit:{commit}:{path}")
    except TierCRulesError as exc:
        return f"parse failed: {exc}"
    return rules, commit


class GitError(RuntimeError):
    """git の非 0 終了 / タイムアウト / 起動失敗。"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TierCRulesSource:
    """Magickit → clone → clone-stale の順に六ヶ条を読む。

    ``allow_fetch=False`` は fetch しない読み手 (判断材料の CLI、Obj-1-1/1-2)。fetch するのは
    Conductor の 1 プロセスだけにする。
    """

    def __init__(
        self,
        *,
        clone: Path,
        docs_path: str = DEFAULT_DOCS_PATH,
        magickit: MagickitRulesFetcher | None = None,
        fetch_min_interval_s: float = DEFAULT_FETCH_MIN_INTERVAL_S,
        allow_fetch: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], str] = _utc_now,
    ) -> None:
        self.clone = clone
        self.docs_path = docs_path
        self.magickit = magickit
        self.fetch_min_interval_s = fetch_min_interval_s
        self.allow_fetch = allow_fetch
        self._monotonic = monotonic
        self._now = now
        self._last_fetch_at: float | None = None
        self._last_fetch_error: str | None = None
        self.last_magickit_error: str | None = None

    # -- git -------------------------------------------------------------------------------

    def _git(self, *args: str) -> bytes:
        """``git -C <clone> <args>``。shell は通さず、プロンプトは出さない。"""
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.clone), *args],
                capture_output=True,
                timeout=GIT_TIMEOUT_S,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {args[0]}: {exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise GitError(f"git {args[0]} exit {proc.returncode}: {err[-1] if err else ''}")
        return proc.stdout

    def _resolve_commit(self) -> str:
        out = self._git("rev-parse", "--verify", "--quiet", f"{DOCS_REF}^{{commit}}")
        sha = out.decode("ascii", "replace").strip()
        if not _FULL_SHA_RE.fullmatch(sha):
            raise GitError(f"rev-parse {DOCS_REF} gave {sha!r}")
        return sha

    def check_clone(self) -> str:
        """clone が実在し ``origin/main`` が解決できることを確かめ、その commit を返す。

        ``clone`` 自身が git の作業ディレクトリ (または bare) でなければ拒否する — 親ディレクトリの
        別リポジトリを拾わないため。pin: ``tests/test_tierc_rules_source.py::TestCheckClone``。
        """
        if not self.clone.is_dir():
            raise TierCRulesSourceError(f"spirrow-docs clone {self.clone} does not exist")
        try:
            git_dir = Path(self._git("rev-parse", "--absolute-git-dir").decode().strip())
            commit = self._resolve_commit()
        except GitError as exc:
            raise TierCRulesSourceError(
                f"spirrow-docs clone {self.clone} is not usable: {exc}"
            ) from exc
        clone = self.clone.resolve()
        if git_dir.resolve() not in (clone, (clone / ".git").resolve()):
            raise TierCRulesSourceError(
                f"{self.clone} is not itself a git clone (git dir is {git_dir})"
            )
        return commit

    def _maybe_fetch(self) -> None:
        if not self.allow_fetch:
            return
        now = self._monotonic()
        if self._last_fetch_at is not None and now - self._last_fetch_at < (
            self.fetch_min_interval_s
        ):
            return
        self._last_fetch_at = now
        try:
            self._git("fetch", "--no-tags", "--quiet", "origin", _FETCH_REFSPEC)
        except GitError as exc:
            self._last_fetch_error = str(exc)
        else:
            self._last_fetch_error = None

    def _load_from_clone(self) -> LoadedRules:
        self._maybe_fetch()
        try:
            commit = self._resolve_commit()
            data = self._git("show", f"{commit}:{self.docs_path}")
        except GitError as exc:
            raise TierCRulesSourceError(f"clone {self.clone}: {exc}") from exc
        try:
            rules = parse_tierc_rules(data, source=f"clone:{commit}:{self.docs_path}")
        except TierCRulesError as exc:
            raise TierCRulesSourceError(str(exc)) from exc
        if self._last_fetch_error is not None:
            return LoadedRules(
                rules=rules,
                commit=commit,
                via="clone-stale",
                fetched_at=self._now(),
                note=f"fetch 失敗、コミット {commit} で判定 ({self._last_fetch_error})",
            )
        return LoadedRules(rules=rules, commit=commit, via="clone", fetched_at=self._now())

    # -- public ----------------------------------------------------------------------------

    def load(self) -> LoadedRules:
        """有効な版を 1 つ返す。どの経路でも得られなければ :class:`TierCRulesSourceError`。"""
        self.last_magickit_error = None
        if self.magickit is not None:
            try:
                payload: Any = self.magickit()
            except Exception as exc:  # どんな失敗も「届かなかった」として clone へ
                self.last_magickit_error = f"{type(exc).__name__}: {exc}"
            else:
                checked = validate_magickit_payload(payload, docs_path=self.docs_path)
                if isinstance(checked, str):
                    self.last_magickit_error = checked
                else:
                    rules, commit = checked
                    return LoadedRules(
                        rules=rules, commit=commit, via="magickit", fetched_at=self._now()
                    )
        return self._load_from_clone()
