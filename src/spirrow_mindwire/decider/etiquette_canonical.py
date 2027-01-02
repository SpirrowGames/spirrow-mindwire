"""One canonical-text fetch per tick, the second-stage prompt and the bounce record (D-3e, D-3k).

Spec: thread T-question-etiquette-obligations-and-jev —

* D-3e (Bohr msg-12875): one fetch result ``{commit, sha256, text}``, re-read each tick, feeds
  everything: the model input (system = the fixed instruction + the full canonical text, user =
  the ASK), the heading check, the log fields ``etiquette_commit`` / ``etiquette_sha256`` and the
  bounce text's ``@<commit12>``. Pinned by
  ``tests/test_etiquette_canonical.py::test_swap_a_to_b_in_one_process``.
* D-3k (msg-12907): a bounce record always carries ``etiquette_commit``, ``requirement`` and
  ``span`` (``tests/test_etiquette_canonical.py::test_bounce_record_fields``).

The fetcher is the caller's (the canonical source is read the same way as the six articles,
T-tierc-rules-source-in-spirrow-docs); a fetch that raises or returns nothing makes the text
unavailable for that tick, which is D-3b row 3 (deliver, no inference).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

from .etiquette_verdict import CheckedReply

logger = logging.getLogger(__name__)

ETIQUETTE_INSTRUCTION = (
    "You check one question addressed to a person against the question etiquette below. "
    'Reply with one JSON object only: {"verdict": "conforms" | "violates" | "unjudgeable", '
    '"requirement": <the exact heading of the violated section, without # marks, or "">, '
    '"span": <the exact substring of the question that violates it, or "">}.'
)


@dataclass(frozen=True)
class CanonicalText:
    commit: str
    sha256: str
    text: str

    @property
    def commit12(self) -> str:
        return self.commit[:12]


class CanonicalPerTick:
    """Calls *fetch* at most once per tick key; the same result serves the whole tick."""

    def __init__(self, fetch: Callable[[], CanonicalText | None]) -> None:
        self._fetch = fetch
        self._tick: Hashable | None = None
        self._value: CanonicalText | None = None
        self._fetched = False

    def get(self, tick: Hashable) -> CanonicalText | None:
        if not self._fetched or tick != self._tick:
            self._tick = tick
            self._fetched = True
            try:
                self._value = self._fetch()
            except Exception:
                logger.warning("etiquette canonical fetch failed; unavailable", exc_info=True)
                self._value = None
        return self._value


def build_messages(canonical: CanonicalText, ask: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": f"{ETIQUETTE_INSTRUCTION}\n\n{canonical.text}"},
        {"role": "user", "content": ask},
    ]


def log_fields(canonical: CanonicalText) -> dict[str, str]:
    return {"etiquette_commit": canonical.commit, "etiquette_sha256": canonical.sha256}


def bounce_record(canonical: CanonicalText, reply: CheckedReply) -> dict[str, Any]:
    return {
        **log_fields(canonical),
        "verdict": str(reply.verdict),
        "requirement": reply.requirement,
        "span": reply.span,
    }


def bounce_text(canonical: CanonicalText, reply: CheckedReply) -> str:
    return (
        "This question was returned for rewriting under "
        f"platform:question-etiquette@{canonical.commit12} — {reply.requirement}: "
        f"「{reply.span}」"
    )


__all__ = [
    "ETIQUETTE_INSTRUCTION",
    "CanonicalPerTick",
    "CanonicalText",
    "bounce_record",
    "bounce_text",
    "build_messages",
    "log_fields",
]
