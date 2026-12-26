"""Source-side drift check for the composer-v4 etiquette rule map (PR-E).

Thread T-decision-composer-prompt-v4-question-etiquette, msg-13186 (E moved up, fail-closed)
and msg-13203 (compare a content digest of ``question-etiquette.md``, not the docs repo HEAD).

Reader: a person re-checking :mod:`.etiquette_norms` against the source. :func:`check_source`
is a comparator only: it takes a document the caller already loaded (for instance through
:class:`spirrow_mindwire.question_etiquette.CanonicalDocSource`, the §7 distribution path)
and the pin. No code here loads the canonical document or fails a gate on the verdict;
automatic source-side detection is deferred (PR #762 gate round 1, Obj-1-6, fix_cut), and
a change to the source document leaves the tests green. No copy of the source is kept here.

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

PINNED_SOURCE_SHA256: str | None = (
    "d779e4a0211a2059320239d8055850aeab499a1b14c51580fa403b6d374ae233"
)
"""sha256 of the bytes of ``docs/platform/question-etiquette.md`` (v1.2, spirrow-docs
@ ``66bdf9beb369``) the rule map was checked against. The value is Fermi's pin, confirmed
``match`` through the loop's own read path (``CanonicalDocSource``) in msg-13949. Moving
it means re-checking every :mod:`.etiquette_norms` row against the new source."""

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
