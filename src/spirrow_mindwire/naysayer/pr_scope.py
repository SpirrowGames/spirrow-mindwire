"""Which gate objections are about this pull request, decided by the driver and not the model.

Thread ``T-magickit-conditional-task-update-atomic-append-blocked-by-release`` (spirrow-magickit
PR #131): after a base-sync merge, the gate kept REQUEST_CHANGES on ``web/stops.py`` /
``core/stop_ledger.py`` / ``config.py`` — files main had changed, which PR #131's own diff (three
files) never touched. The model was handed the right PR diff and still objected outside it.

The rule here is mechanical, and the model is never asked to apply it:

* the PR's file set is read from the ``diff --git`` sections of the PR diff the gate fetched (the
  same text ``gh pr diff`` prints), by :func:`pr_diff_paths`;
* each objection's ``where`` is searched for path-shaped tokens (:func:`where_paths`);
* an objection is **out of scope** only when at least one path was found in ``where`` and none of
  them is a file of the PR. Anything the driver cannot read — no path in ``where``, or a PR diff
  section whose header could not be parsed — is in scope. That is the fail-closed direction: the
  gate stays shut rather than waving an objection through on a guess.

What being out of scope does is decided in :mod:`.pr_review`; the issue text that records it is
rendered here, so the fingerprint that de-duplicates issues has one spelling.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from .naysayer_ignore import split_diff_by_file

# Extensions that make a slash-less token a file name (``config.py``). A token with a ``/`` needs
# only some extension in its last segment. Kept short and boring on purpose: a token this list
# misses is simply not a path, which keeps the objection in scope.
_FILE_EXTENSIONS = frozenset(
    {
        "c", "cc", "cfg", "cpp", "cs", "css", "go", "h", "hpp", "html", "ini", "java", "js",
        "json", "jsx", "kt", "lock", "md", "ps1", "psm1", "py", "pyi", "rs", "sh", "sql",
        "toml", "ts", "tsx", "txt", "xml", "yaml", "yml",
    }
)  # fmt: skip
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/]+")
# Line references and anchors drop out of the fingerprint: the same defect is cited at :120 in one
# round and :123 in the next once the file above it moves.
_LINE_REF_RE = re.compile(r"(?::\d+(?:-\d+)?|(?<![A-Za-z0-9_])#?L\d+(?:-L?\d+)?)\b")
_WS_RE = re.compile(r"\s+")
_SEPARATOR_RE = re.compile(r"[\s:]+")

OUT_OF_SCOPE_ISSUE_MARKER = "<!-- mindwire:out-of-scope-objection fp="
OUT_OF_SCOPE_ISSUE_LABEL = "naysayer:out-of-scope"
_FP_RE = re.compile(re.escape(OUT_OF_SCOPE_ISSUE_MARKER) + r"(?P<fp>[0-9a-f]{16}) -->")


@dataclass(frozen=True)
class PrPaths:
    """The PR diff's file set. ``complete`` is ``False`` when a section header was unreadable."""

    paths: frozenset[str]
    complete: bool

    @property
    def usable(self) -> bool:
        return self.complete and bool(self.paths)


def pr_diff_paths(diff: str) -> PrPaths:
    """Every path a ``diff --git`` section of ``diff`` names (both sides of a rename)."""
    paths: set[str] = set()
    complete = True
    for section in split_diff_by_file(diff):
        if not section.text.startswith("diff --git "):
            continue  # the preamble before the first section, if any
        if not section.paths:
            complete = False
        paths.update(section.paths)
    return PrPaths(paths=frozenset(paths), complete=complete)


def _looks_like_path(token: str) -> bool:
    last = token.rstrip("/").rsplit("/", 1)[-1]
    if "." not in last.strip("."):
        return False
    ext = last.rsplit(".", 1)[-1].lower()
    if "/" in token:
        return bool(ext) and ext.isalnum()
    return ext in _FILE_EXTENSIONS


def where_paths(where: str) -> tuple[str, ...]:
    """The path-shaped tokens of ``where``, in order, without duplicates.

    ``src/a.py:put_stops`` → ``("src/a.py",)``; ``a.py:12 and b/c.md`` → both. A ``./`` prefix is
    dropped. Prose, symbols and version strings (``StopLedger.append``, ``v1.2``) are not paths.
    """
    found: list[str] = []
    for token in _TOKEN_RE.findall(where):
        token = token.strip(".-/")
        while token.startswith("./"):
            token = token[2:]
        if token and _looks_like_path(token):
            found.append(token)
    return tuple(dict.fromkeys(found))


def _path_matches(cited: str, pr_path: str) -> bool:
    """Equal, or one is the other with leading directories dropped (``a/b.py`` vs ``b.py``)."""
    return cited == pr_path or pr_path.endswith("/" + cited) or cited.endswith("/" + pr_path)


def objection_in_scope(where: str, pr: PrPaths) -> bool:
    """``False`` only when ``where`` names files and none of them is in the PR (fail-closed)."""
    if not pr.usable:
        return True
    cited = where_paths(where)
    if not cited:
        return True
    return any(_path_matches(c, p) for c in cited for p in pr.paths)


# ── issue text ──────────────────────────────────────────────────────────────────────────────


def _normalise_where(where: str) -> str:
    """Line references dropped; ``:`` and whitespace runs read as one separator; lower case."""
    return _SEPARATOR_RE.sub(" ", _LINE_REF_RE.sub(" ", where)).strip().lower()


def objection_fingerprint(repo_slug: str, objection_class: str, where: str) -> str:
    """16 hex chars over (repo, class, ``where`` without line numbers). The de-dup key."""
    key = "\n".join((repo_slug.lower(), objection_class.strip().lower(), _normalise_where(where)))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def fingerprints_in(bodies: Iterable[str]) -> frozenset[str]:
    return frozenset(m.group("fp") for body in bodies for m in _FP_RE.finditer(body or ""))


def neutralise(text: str, limit: int) -> str:
    """One line of model-written text, safe to place in a posted body or an issue.

    No HTML comments (they could forge a driver marker), no ``@`` mentions (they would notify),
    no line breaks (they could start a column-zero ``VERDICT:`` line), bounded length.
    """
    text = _WS_RE.sub(" ", text).strip()
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;").replace("@", "@​")
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class OutOfScopeIssue:
    fingerprint: str
    title: str
    body: str


def render_out_of_scope_issue(
    *,
    repo_slug: str,
    pr_slug: str,
    head_sha: str,
    objection_class: str,
    where: str,
    evidence: str,
    fix_min: str,
) -> OutOfScopeIssue:
    """The issue for one out-of-scope blocking objection. Fixed form; no model call."""
    fp = objection_fingerprint(repo_slug, objection_class, where)
    title = f"[naysayer 範囲外] {neutralise(objection_class, 40)}: {neutralise(where, 120)}"
    where_code = neutralise(where, 300).replace("`", "'")
    lines = [
        "The PR gate raised this objection while reviewing "
        f"{pr_slug} at `{head_sha[:12]}`. Its `where` names no file in that pull request's "
        "diff, so the gate recorded it as pre-existing code (範囲外（既存コード）) and did not "  # noqa: RUF001
        "count it toward the verdict. It is filed here so it is not lost.",
        "",
        f"- class: `{neutralise(objection_class, 80)}`",
        f"- where: `{where_code}`",
        f"- evidence: {neutralise(evidence, 2000) or '(none given)'}",
    ]
    if fix_min.strip():
        lines.append(f"- smallest fix suggested: {neutralise(fix_min, 1000)}")
    lines += [
        "",
        "The text above is the naysayer's, copied by the driver without checking it. Confirm the "
        "defect against the code before acting on it.",
        "",
        f"{OUT_OF_SCOPE_ISSUE_MARKER}{fp} -->",
    ]
    return OutOfScopeIssue(fingerprint=fp, title=title, body="\n".join(lines))


__all__ = [
    "OUT_OF_SCOPE_ISSUE_LABEL",
    "OUT_OF_SCOPE_ISSUE_MARKER",
    "OutOfScopeIssue",
    "PrPaths",
    "fingerprints_in",
    "neutralise",
    "objection_fingerprint",
    "objection_in_scope",
    "pr_diff_paths",
    "render_out_of_scope_issue",
    "where_paths",
]
