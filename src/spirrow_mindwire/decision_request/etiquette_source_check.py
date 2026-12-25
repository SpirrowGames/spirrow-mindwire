"""Source-side drift check for the composer-v4 etiquette rule map (PR-E).

Thread T-decision-composer-prompt-v4-question-etiquette, msg-13186 (E moved up, fail-closed)
and msg-13203 (compare a content digest of ``question-etiquette.md``, not the docs repo HEAD).

Reader: the PR gate / CI reader of :mod:`.etiquette_norms`. The check reads the document
through the loop's existing docs clone (:class:`spirrow_mindwire.question_etiquette.
CanonicalDocSource`, the §7 distribution path), so no copy of the source is kept here.

The verdict is one of three, and only ``match`` passes:

* ``match`` — the blob's sha256 equals :data:`PINNED_SOURCE_SHA256`.
* ``drift`` — it differs: re-check the rule map against the source and move the pin.
* ``unreadable`` — no pin is set, or the clone did not yield the document.

pin: ``tests/test_etiquette_source_check.py::test_only_match_passes`` and
``tests/test_etiquette_source_check.py::test_unpinned_is_unreadable_not_match``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..question_etiquette import DocUnavailable, LoadedDoc

PINNED_SOURCE_SHA256: str | None = None
"""sha256 of the bytes of ``docs/platform/question-etiquette.md`` the rule map was checked
against. Unset: the implementer could not compute the blob digest from inside this repository
(see the PR-E report in the thread), so the check reports ``unreadable`` until it is set."""

Verdict = Literal["match", "drift", "unreadable"]


@dataclass(frozen=True)
class SourceCheck:
    verdict: Verdict
    detail: str

    @property
    def ok(self) -> bool:
        return self.verdict == "match"


def check_source(loaded: LoadedDoc | DocUnavailable, pinned: str | None) -> SourceCheck:
    """Compare one read of the source with the pinned digest. Never passes by default."""
    if pinned is None:
        return SourceCheck("unreadable", "no source digest is pinned")
    if isinstance(loaded, DocUnavailable):
        return SourceCheck("unreadable", loaded.reason)
    if loaded.sha256 != pinned:
        return SourceCheck(
            "drift",
            f"source @ {loaded.commit[:12]} sha256 {loaded.sha256} != pinned {pinned}; "
            "re-check the rule map against the source",
        )
    return SourceCheck("match", f"source @ {loaded.commit[:12]} matches the pin")


__all__ = ["PINNED_SOURCE_SHA256", "SourceCheck", "Verdict", "check_source"]
