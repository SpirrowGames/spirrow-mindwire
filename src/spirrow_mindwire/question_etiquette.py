"""Read the question-etiquette canonical text and build the block the three roles read.

T-question-etiquette-obligations-and-jev PR-1. The canonical text is spirrow-docs
``docs/platform/question-etiquette.md`` (id ``platform:question-etiquette``); mindwire keeps no
copy of it (Fermi msg-12789 request 3). The read path inherits the git mechanics of
:class:`~spirrow_mindwire.decider.rules_source.TierCRulesSource` unchanged (``origin/main`` only,
fetch at most every ``fetch_min_interval_s``, a failed fetch reads the fetched version as
``clone-stale``), so the six-articles read path itself is not modified (Bohr msg-12842 D-1). The
only differences: the body is returned as text rather than parsed as TOML, a failure is a
:class:`DocUnavailable` value rather than an exception, and there is no Magickit route (no
Magickit tool serves this document; the clone is the only route, PR #723 round 1 advisory 5).

The whole file is read; no section is extracted. Over ``MAX_CHARS`` (12,000) it is
:class:`DocUnavailable`, never truncated (msg-12842 D-1). pin:
``tests/test_question_etiquette.py::test_over_limit_is_unavailable_not_truncated``. An empty or
whitespace-only file is :class:`DocUnavailable` too, so a blanked canonical text reads as
UNAVAILABLE rather than as a loaded block with no rules. pin:
``tests/test_question_etiquette.py::test_blank_document_is_unavailable``.

Freshness: the block is read again at every role spawn / delivered turn, from the latest revision
of ``origin/main`` the clone has fetched, and the clone fetches at most once per
``fetch_min_interval_s``. So a revised canonical text reaches the loop with no re-copy and no
restart (msg-12789 acceptance 3), at the first turn after the clone's next fetch, not necessarily
the very next turn. pins:
``tests/test_question_etiquette.py::test_revision_waits_for_the_fetch_interval`` and
``tests/test_question_etiquette.py::test_implementer_prompt_carries_obligation_and_revised_block``
(and its proposer / naysayer counterparts, run with ``fetch_min_interval_s=0``).
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spirrow_mindwire.decider.rules_source import (
    DEFAULT_FETCH_MIN_INTERVAL_S,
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
    """spirrow-docs の 1 つの文書を本文のまま読む (clone → clone-stale)。

    The git operations are the parent's, unchanged. ``load`` (the six-articles TOML parse) is
    not used on this class, and neither is the parent's Magickit route: the constructor takes no
    ``magickit`` argument.
    """

    def __init__(
        self,
        *,
        clone: Path,
        docs_path: str = ETIQUETTE_DOCS_PATH,
        fetch_min_interval_s: float = DEFAULT_FETCH_MIN_INTERVAL_S,
        allow_fetch: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        max_chars: int = MAX_CHARS,
    ) -> None:
        super().__init__(
            clone=clone,
            docs_path=docs_path,
            fetch_min_interval_s=fetch_min_interval_s,
            allow_fetch=allow_fetch,
            monotonic=monotonic,
        )
        self.max_chars = max_chars

    def _accept(self, data: bytes) -> str | DocUnavailable:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            return DocUnavailable(f"{self.docs_path} is not UTF-8: {exc}")
        if not text.strip():
            return DocUnavailable(f"{self.docs_path} is empty")
        if len(text) > self.max_chars:
            return DocUnavailable(
                f"{self.docs_path} is {len(text)} chars, over the {self.max_chars}-char limit"
            )
        return text

    def load_text(self) -> LoadedDoc | DocUnavailable:
        """有効な版を 1 つ返す。clone から得られなければ :class:`DocUnavailable`。

        例外は投げない: 読めないことはブロックの UNAVAILABLE 行として役に伝える (msg-12842 D-2)。
        """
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
