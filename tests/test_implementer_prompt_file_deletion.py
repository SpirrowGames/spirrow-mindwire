"""The implementer prompt's file-deletion boundary (T-implementer-prompt-allows-git-rm-on-feature).

Human ruling (msg-15748, Takahito 2027-01-01): removing a git-tracked file on a feature branch
(``git rm``, or deleting it and committing) is ALLOWED; every other deletion (untracked files,
files outside the repository, branches, remote refs) stays FORBIDDEN; the other FORBIDDEN items
are unchanged. Design msg-15764 (naysayer go on it): the clause and the phrase are checked whole,
after whitespace normalisation, so a word elsewhere in the paragraph cannot satisfy them.
"""

from __future__ import annotations

import re

from spirrow_mindwire.adapters.implementer import (
    _BASE_IMPLEMENTER_SYSTEM_PROMPT,
    _DEFAULT_IMPLEMENTER_SYSTEM_PROMPT,
)

_ALLOW_CLAUSE = (
    "removing a file that git tracks, on your feature/* branch, with `git rm` "
    "(or by deleting it and committing the deletion);"
)
_FORBID_PHRASE = (
    "deleting anything else (untracked files, files outside the repository, branches, remote refs),"
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _section(prompt: str, header: str) -> str:
    """Return the paragraph that starts with ``header`` (up to the next blank line)."""
    match = re.search(rf"(?:^|\n)({re.escape(header)})", prompt)
    assert match is not None, f"header not found in implementer prompt: {header!r}"
    start = match.start(1)
    end = prompt.find("\n\n", start + 1)
    return prompt[start : end if end != -1 else len(prompt)]


def test_allowed_carries_the_tracked_file_removal_clause_whole() -> None:
    section = _norm(_section(_BASE_IMPLEMENTER_SYSTEM_PROMPT, "ALLOWED (Tier A)"))
    assert _norm(_ALLOW_CLAUSE) in section


def test_forbidden_keeps_the_residual_deletion_ban_and_the_other_items() -> None:
    section = _norm(_section(_BASE_IMPLEMENTER_SYSTEM_PROMPT, "FORBIDDEN (Tier C"))
    assert _norm(_FORBID_PHRASE) in section
    assert "deleting files," not in section
    for item in (
        "merging to or pushing to main,",
        "force-push,",
        "history rewrite (rebase / reset --hard / filter-branch),",
        "writing to Drive,",
        "any external publish/post/send.",
    ):
        assert _norm(item) in section, item


def test_rendered_prompt_carries_both_clause_and_phrase() -> None:
    rendered = _norm(_DEFAULT_IMPLEMENTER_SYSTEM_PROMPT)
    assert _norm(_ALLOW_CLAUSE) in rendered
    assert _norm(_FORBID_PHRASE) in rendered
