"""Read the question-etiquette canonical text and build the block the three roles read.

T-question-etiquette-obligations-and-jev PR-1. The canonical text is spirrow-docs
``docs/platform/question-etiquette.md`` (id ``platform:question-etiquette``); mindwire keeps no
copy of it (Fermi msg-12789 request 3). The read path inherits the git mechanics of
:class:`~spirrow_mindwire.decider.rules_source.TierCRulesSource` unchanged (``origin/main`` only,
fetch at most every ``fetch_min_interval_s``, a failed fetch reads the fetched version as
``clone-stale``), so the six-articles read path itself is not modified (Bohr msg-12842 D-1). The
only differences: the body is returned as text rather than parsed as TOML, and a failure is a
:class:`DocUnavailable` value rather than an exception.

The whole file is read; no section is extracted. Over ``MAX_CHARS`` (12,000) it is
:class:`DocUnavailable`, never truncated (msg-12842 D-1). pin:
``tests/test_question_etiquette.py::test_over_limit_is_unavailable_not_truncated``.

The block is read again at every role spawn / delivered turn, so a revised canonical text reaches
the next turn with no re-copy and no restart (msg-12789 acceptance 3). pin:
``tests/test_question_etiquette.py::test_implementer_prompt_carries_obligation_and_revised_block``
(and its proposer / naysayer counterparts).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from spirrow_mindwire.decider.rules_source import (
    _FULL_SHA_RE,
    GitError,
    RulesVia,
    TierCRulesSource,
    TierCRulesSourceError,
)

ETIQUETTE_DOC_ID = "platform:question-etiquette"
ETIQUETTE_DOCS_PATH = "docs/platform/question-etiquette.md"
MAX_CHARS = 12_000
"""本文の上限 (字数)。超えたら unavailable (msg-12842 D-1)。"""

BLOCK_HEADING = "QUESTION ETIQUETTE"


@dataclass(frozen=True)
class LoadedDoc:
    """1 回の取得結果。``commit`` と ``text`` は必ず同じ版から出る。"""

    commit: str
    sha256: str
    """そのコミットの blob のバイト列の sha256。"""
    via: RulesVia
    text: str
    note: str | None = None


@dataclass(frozen=True)
class DocUnavailable:
    """有効な版を得られなかった。途中で切った本文は持たない。"""

    reason: str


class CanonicalDocSource(TierCRulesSource):
    """spirrow-docs の 1 つの文書を本文のまま読む (Magickit → clone → clone-stale)。

    The git operations are the parent's, unchanged. ``load`` (the six-articles TOML parse) is
    not used on this class.
    """

    def __init__(self, *, max_chars: int = MAX_CHARS, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.max_chars = max_chars

    def _accept(self, data: bytes) -> str | DocUnavailable:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            return DocUnavailable(f"{self.docs_path} is not UTF-8: {exc}")
        if len(text) > self.max_chars:
            return DocUnavailable(
                f"{self.docs_path} is {len(text)} chars, over the {self.max_chars}-char limit"
            )
        return text

    def _from_magickit(self, payload: Any) -> LoadedDoc | str:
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
        if path != self.docs_path:
            return f"path {path!r} != {self.docs_path!r}"
        if not isinstance(content, str):
            return "content is not a string"
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            return f"content is not encodable as UTF-8: {exc}"
        actual = hashlib.sha256(data).hexdigest()
        if sha != actual:
            return f"sha256 {sha!r} does not match content ({actual})"
        accepted = self._accept(data)
        if isinstance(accepted, DocUnavailable):
            return accepted.reason
        return LoadedDoc(commit=commit, sha256=actual, via="magickit", text=accepted)

    def load_text(self) -> LoadedDoc | DocUnavailable:
        """有効な版を 1 つ返す。どの経路でも得られなければ :class:`DocUnavailable`。

        例外は投げない: 読めないことはブロックの UNAVAILABLE 行として役に伝える (msg-12842 D-2)。
        """
        self.last_magickit_error = None
        if self.magickit is not None:
            try:
                payload: Any = self.magickit()
            except Exception as exc:  # どんな失敗も「届かなかった」として clone へ
                self.last_magickit_error = f"{type(exc).__name__}: {exc}"
            else:
                checked = self._from_magickit(payload)
                if isinstance(checked, str):
                    self.last_magickit_error = checked
                else:
                    return checked
        try:
            self.check_clone()
            self._maybe_fetch()
            commit = self._resolve_commit()
            data = self._git("show", f"{commit}:{self.docs_path}")
        except (GitError, TierCRulesSourceError) as exc:
            return DocUnavailable(f"clone {self.clone}: {exc}")
        accepted = self._accept(data)
        if isinstance(accepted, DocUnavailable):
            return accepted
        sha = hashlib.sha256(data).hexdigest()
        if self._last_fetch_error is not None:
            return LoadedDoc(
                commit=commit,
                sha256=sha,
                via="clone-stale",
                text=accepted,
                note=f"fetch failed, read commit {commit} ({self._last_fetch_error})",
            )
        return LoadedDoc(commit=commit, sha256=sha, via="clone", text=accepted)


def render_etiquette_block(result: LoadedDoc | DocUnavailable) -> str:
    """The block the three roles read: the heading and the canonical text, or one UNAVAILABLE line.

    pin: ``tests/test_question_etiquette.py::test_render_block_loaded`` /
    ``tests/test_question_etiquette.py::test_render_block_unavailable_is_one_line``.
    """
    if isinstance(result, DocUnavailable):
        reason = " ".join(result.reason.split())
        return f"{BLOCK_HEADING} — UNAVAILABLE ({reason})"
    stale = f", note={' '.join(result.note.split())}" if result.note else ""
    return (
        f"{BLOCK_HEADING} (canonical: {ETIQUETTE_DOC_ID} @ {result.commit[:12]}, "
        f"via={result.via}{stale})\n{result.text.rstrip()}"
    )


class QuestionEtiquette:
    """Renders the block from a source; never raises (an unexpected error is an UNAVAILABLE line).

    Synchronous (git subprocesses): the adapters call :meth:`render` through
    ``asyncio.to_thread`` at spawn so the conductor's event loop is not held.
    """

    def __init__(self, source: CanonicalDocSource) -> None:
        self.source = source

    def render(self) -> str:
        try:
            result = self.source.load_text()
        except Exception as exc:  # 読めないことを役に伝える。ターンは止めない
            result = DocUnavailable(f"{type(exc).__name__}: {exc}")
        return render_etiquette_block(result)


def join_prompt(system_prompt: str, etiquette_block: str) -> str:
    """The system prompt a session is spawned with: the adapter's prompt plus the block, if any."""
    if not etiquette_block:
        return system_prompt
    return f"{system_prompt}\n\n{etiquette_block}"


__all__ = [
    "BLOCK_HEADING",
    "ETIQUETTE_DOCS_PATH",
    "ETIQUETTE_DOC_ID",
    "MAX_CHARS",
    "CanonicalDocSource",
    "DocUnavailable",
    "LoadedDoc",
    "QuestionEtiquette",
    "join_prompt",
    "render_etiquette_block",
]
