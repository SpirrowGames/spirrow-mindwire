"""Driver-side checks for a repo-read review: evidence (rule 5), change (rule 4), ledger (rule 10).

Thread ``T-naysayer-reads-the-repo-read-only``, PR-2 (design v1 msg-10566 §2, v2 msg-10569 §2',
v3 msg-10571 §2'', v4 msg-10573 correction). Rules 1-14 themselves are in
``spec/NAYSAYER_REPO_READ_RULES.md`` (:func:`load_repo_read_rules`).

Nothing here is wired to a live gate yet: switching the PR gate to the tool round-trip is PR-3,
behind a setting that defaults to off. This module is the contract that wiring will call.

Contract (each clause pinned by a test in ``tests/test_naysayer_repo_read_verify.py``):

- Every evidence item is checked on its own and gets one of ``ok`` / ``not_found`` /
  ``quote_mismatch`` / ``not_received`` (msg-10571 §2''): (i) the source and path exist at the
  pinned commit and the lines exist, (ii) the quote is on those lines with whitespace normalised,
  (iii) the naysayer received those lines, from the diff or from a tool
  (``test_evidence_verdicts``). ``base`` evidence is limited to the removed side of the diff the
  naysayer was given; nothing reads the base tree (``test_base_evidence_is_diff_removed_side``).
- The driver's disposition is the only thing that decides blocking (msg-10569 §2' Obj-1-4): a
  pre-existing problem is ``advisory/preexisting`` whatever its class; a blocking class none of
  whose evidence is ``ok`` is ``advisory/evidence_unverified``; some but not all ``ok`` keeps it
  blocking with ``evidence_partial``; ``ok`` evidence that touches no changed line makes it
  ``needs_review/not_in_change``, which counts as blocking (rule 4)
  (``test_disposition_order``). A lone ``correctness`` objection whose evidence fails derives
  APPROVE (``test_unverified_correctness_alone_approves``).
- A failure of the check itself (git error, broken record, any exception in the checks) raises
  :class:`ReviewFailedError`; no disposition and no verdict exist for that review (msg-10571 §2'')
  (``test_check_exception_is_review_failed``).
- Rule 10 is recorded, never decided: matches against the settled ledger and matches carrying no
  ``reopens`` naming that entry are counted (``test_ledger_counts_only``). Without a ledger the
  report says ``ledger_connected=False``; refusing to enable in production without it is PR-3's
  start check (msg-10569 §5').
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml

from spirrow_mindwire.github.client import ReviewEvent
from spirrow_mindwire.naysayer.gate_input.hunks import header_path
from spirrow_mindwire.naysayer.pr_review import Objection, ObjectionParse, ObjectionReport
from spirrow_mindwire.naysayer.principles import build_preamble
from spirrow_mindwire.naysayer.repo_read import ReceivedRanges, RepoReader

Verified = Literal["ok", "not_found", "quote_mismatch", "not_received"]
Disposition = Literal["blocking", "advisory", "needs_review"]
DispositionReason = Literal[
    "class_advisory",
    "preexisting",
    "evidence_ok",
    "evidence_partial",
    "evidence_unverified",
    "not_in_change",
]

RULES_MAX_BYTES = 8000
EXPECTED_RULES_VERSION = 1
_DEFAULT_RULES_PATH = Path(__file__).resolve().parents[3] / "spec" / "NAYSAYER_REPO_READ_RULES.md"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_WS_RE = re.compile(r"\s+")


class ReviewFailedError(RuntimeError):
    """The driver's own check failed. The review yields no verdict and is run again."""


class RepoReadRulesError(RuntimeError):
    """The repo-read rules file is missing or malformed (fail-loud, never injected blank)."""


# ── rules file ───────────────────────────────────────────────────────────────────────────────


@lru_cache(maxsize=4)
def _load_rules(path_str: str) -> tuple[str, int]:
    path = Path(path_str)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RepoReadRulesError(f"cannot read {path}: {exc}") from exc
    if len(raw) >= RULES_MAX_BYTES:
        raise RepoReadRulesError(f"{path} is {len(raw)} bytes; the limit is {RULES_MAX_BYTES}")
    text = raw.decode("utf-8")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise RepoReadRulesError(f"{path} has no frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise RepoReadRulesError(f"{path} has an unterminated frontmatter") from None
    meta = yaml.safe_load("\n".join(lines[1:end]))
    version = meta.get("version") if isinstance(meta, dict) else None
    if version != EXPECTED_RULES_VERSION or isinstance(version, bool):
        raise RepoReadRulesError(
            f"{path} is version {version!r}; this build expects {EXPECTED_RULES_VERSION}"
        )
    return text, version


def load_repo_read_rules(path: Path | None = None) -> tuple[str, int]:
    """``(text, repo_read_rules_version)``; the text is injected after the SOT when repo-read is on.

    Pinned by ``test_rules_file_loads_under_limit`` and ``test_rules_loader_refuses``.
    """
    return _load_rules(str(path or _DEFAULT_RULES_PATH))


def build_repo_read_preamble(path: Path | None = None) -> str:
    """The SOT preamble unchanged, then the repo-read rules (msg-10569 §5').

    For the repo-read path only; the existing path keeps :func:`.principles.build_preamble`.
    Pinned by ``test_repo_read_preamble_appends_after_sot``.
    """
    text, version = load_repo_read_rules(path)
    return (
        f"{build_preamble()}\n\n"
        f"[naysayer repo_read_rules_version={version} — injected verbatim after the SOT]\n\n"
        f"{text}"
    )


# ── objection fields ─────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EvidenceItem:
    source: str
    path: str
    line_start: int
    line_end: int
    quote: str


@dataclass(frozen=True)
class Preexisting:
    path: str
    symbol: str


@dataclass(frozen=True)
class Reopens:
    ledger_id: str
    new_fact_evidence: tuple[EvidenceItem, ...]


@dataclass(frozen=True)
class ImpactScan:
    symbol: str
    callers_checked: str
    result: str


@dataclass(frozen=True)
class RepoReadFields:
    """The repo-read keys of one objection element (msg-10566 §2, msg-10569 §2').

    ``malformed_evidence`` counts evidence entries that were not a well-formed object; they are
    never ``ok`` and they count in the total, so a malformed entry cannot raise the ratio.
    """

    evidence: tuple[EvidenceItem, ...] = ()
    malformed_evidence: int = 0
    preexisting: Preexisting | None = None
    reopens: Reopens | None = None
    late_reason: str = ""
    impact_scan: tuple[ImpactScan, ...] = ()


def _str(d: Mapping[str, Any], key: str) -> str:
    v = d.get(key)
    return v if isinstance(v, str) else ""


def _int(d: Mapping[str, Any], key: str) -> int | None:
    v = d.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _evidence_list(value: object) -> tuple[tuple[EvidenceItem, ...], int]:
    if not isinstance(value, list):
        return (), 0
    items: list[EvidenceItem] = []
    bad = 0
    for e in value:
        if not isinstance(e, dict):
            bad += 1
            continue
        start, end = _int(e, "line_start"), _int(e, "line_end")
        src, path = _str(e, "source"), _str(e, "path")
        if start is None or not src or not path:
            bad += 1
            continue
        items.append(
            EvidenceItem(src, path, start, end if end is not None else start, _str(e, "quote"))
        )
    return tuple(items), bad


def read_fields(element: object) -> RepoReadFields:
    """Read the repo-read keys of one raw objection element. Never raises."""
    if not isinstance(element, dict):
        return RepoReadFields()
    evidence, bad = _evidence_list(element.get("evidence"))
    pre = element.get("preexisting")
    preexisting = (
        Preexisting(_str(pre, "path"), _str(pre, "symbol"))
        if isinstance(pre, dict) and _str(pre, "path")
        else None
    )
    ro = element.get("reopens")
    reopens = (
        Reopens(_str(ro, "ledger_id"), _evidence_list(ro.get("new_fact_evidence"))[0])
        if isinstance(ro, dict) and _str(ro, "ledger_id")
        else None
    )
    scans = element.get("impact_scan")
    impact = tuple(
        ImpactScan(_str(s, "symbol"), _str(s, "callers_checked"), _str(s, "result"))
        for s in (scans if isinstance(scans, list) else [])
        if isinstance(s, dict)
    )
    return RepoReadFields(evidence, bad, preexisting, reopens, _str(element, "late_reason"), impact)


# ── what the diff handed over ────────────────────────────────────────────────────────────────


@dataclass
class DiffBaseline:
    """The first diff as the naysayer received it.

    ``head_changed``: added line numbers per head path (rule 4's "changed lines").
    ``head_hunks`` / ``base_lines``: the new-side hunk ranges, and the removed rows' text keyed by
    base path and old line number (the only base content anything may cite, msg-10569 §2').
    """

    head_changed: dict[str, set[int]] = field(default_factory=dict)
    head_hunks: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    base_lines: dict[str, dict[int, str]] = field(default_factory=dict)

    def record_into(self, received: ReceivedRanges) -> None:
        for path, spans in self.head_hunks.items():
            for lo, hi in spans:
                received.record("head", path, lo, hi)
        for path, rows in self.base_lines.items():
            for n in rows:
                received.record("base", path, n, n)


def _header_path(text: str) -> str | None:
    """The repository path a ``---``/``+++`` header names, ``None`` for ``/dev/null``.

    A quoted spelling (``"b/src/\\tname.py"``; non-ASCII bytes as octal escapes under Git's default
    ``core.quotePath``) is decoded by :func:`gate_input.hunks.header_path` *before* the ``a/`` /
    ``b/`` prefix is removed, so the key is the path the pinned tree holds. Pinned by
    ``tests/test_naysayer_repo_read_verify.py::test_quoted_path_diff_verifies_and_blocks``.
    """
    if text.startswith('"'):
        decoded = header_path(text)  # raises ValueError on a malformed quoted spelling
    else:
        decoded = text.split("\t", 1)[0]
        if decoded == "/dev/null":
            return None
    return decoded[2:] if decoded[:2] in ("a/", "b/") else decoded


def _hunk_follower_ok(lines: Sequence[str], i: int) -> bool:
    """Whether line ``i`` may follow a hunk whose counts reached zero (EOF, next hunk or file)."""
    if i >= len(lines) or (i == len(lines) - 1 and lines[i] == ""):
        return True
    line = lines[i]
    if line.startswith(("@@ ", "diff ")):
        return True
    return line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")


def diff_baseline(diff_text: str) -> DiffBaseline:
    """Read a unified diff (``git diff`` / GitHub compare form).

    Every hunk must deliver exactly the rows its header declares: a diff that ends before a hunk's
    counts reach zero (truncated), a row that would drive a count below zero, or a hunk-shaped row
    after the counts reach zero (overfull) raises ``ValueError`` and nothing is returned, so no
    declared-but-undelivered line is ever recorded as received. A quoted path header is decoded
    (see :func:`_header_path`). Pinned by
    ``tests/test_naysayer_repo_read_verify.py::test_diff_baseline_rejects_malformed_hunks``.
    """
    out = DiffBaseline()
    old_path: str | None = None
    new_path: str | None = None
    lines = diff_text.split("\n")
    # A final LF leaves one empty element; it is the end of input, never a context row.
    last = len(lines) - 1 if lines and lines[-1] == "" else len(lines)
    i = 0
    while i < last:
        line = lines[i]
        if line.startswith("--- "):
            old_path = _header_path(line[4:])
        elif line.startswith("+++ "):
            new_path = _header_path(line[4:])
        elif line.startswith("@@ "):
            m = _HUNK_RE.match(line)
            if m is None:
                raise ValueError(f"bad hunk header: {line!r}")
            old, new = int(m.group(1)), int(m.group(3))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            hunk_start, hunk_len = new, new_left
            removed: dict[int, str] = {}
            added: set[int] = set()
            i += 1
            while old_left > 0 or new_left > 0:
                if i >= last:
                    raise ValueError(
                        f"truncated hunk {line!r}: {old_left} old / {new_left} new rows missing"
                    )
                row = lines[i]
                kind = row[:1]
                if kind == "\\":
                    i += 1
                    continue
                if kind == "-":
                    if old_left == 0:
                        raise ValueError(f"hunk {line!r} overruns its old count: {row[:80]!r}")
                    removed[old] = row[1:]
                    old += 1
                    old_left -= 1
                elif kind == "+":
                    if new_left == 0:
                        raise ValueError(f"hunk {line!r} overruns its new count: {row[:80]!r}")
                    added.add(new)
                    new += 1
                    new_left -= 1
                elif kind == " " or row == "":
                    if old_left == 0 or new_left == 0:
                        raise ValueError(f"hunk {line!r} overruns its counts: {row[:80]!r}")
                    old += 1
                    new += 1
                    old_left -= 1
                    new_left -= 1
                else:
                    raise ValueError(f"bad hunk row: {row[:80]!r}")
                i += 1
            while i < last and lines[i].startswith("\\"):
                i += 1
            if not _hunk_follower_ok(lines[:last], i):
                raise ValueError(f"hunk {line!r} is followed by an extra row: {lines[i][:80]!r}")
            # Recorded only now, after the hunk delivered exactly what its header declared.
            if new_path is not None and hunk_len:
                out.head_hunks.setdefault(new_path, []).append(
                    (hunk_start, hunk_start + hunk_len - 1)
                )
                if added:
                    out.head_changed.setdefault(new_path, set()).update(added)
            if old_path is not None and removed:
                out.base_lines.setdefault(old_path, {}).update(removed)
            continue
        i += 1
    return out


# ── rule 5: one evidence item ────────────────────────────────────────────────────────────────


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _quote_on(lines: Sequence[str], quote: str) -> bool:
    q = _norm(quote)
    return bool(q) and q in _norm(" ".join(lines))


def _source_id(source: str, reader: RepoReader) -> str | None:
    """Map an evidence ``source`` to a reader source id; ``None`` when it names no pinned tree."""
    if source == "base" or source.startswith("base@"):
        return "base"
    name, _, sha = source.partition("@")
    pinned = {s.source_id: s.sha for s in reader.sources}
    if name not in pinned:
        return None
    if sha and (not _SHA_RE.match(sha) or sha != pinned[name]):
        return None
    if name.startswith("ref:") and not sha:
        return None  # a reference must name its commit (msg-10569 §2')
    return name


def check_evidence(
    item: EvidenceItem, *, reader: RepoReader, baseline: DiffBaseline, received: ReceivedRanges
) -> Verified:
    """Conditions (i)-(iii) of msg-10569 §2', in that order. May raise; :func:`dispose` wraps."""
    if item.line_start < 1 or item.line_end < item.line_start:
        return "not_found"
    sid = _source_id(item.source, reader)
    if sid is None:
        return "not_found"
    span = range(item.line_start, item.line_end + 1)
    if sid == "base":
        rows = baseline.base_lines.get(item.path, {})
        if any(n not in rows for n in span):
            return "not_received"
        lines = [rows[n] for n in span]
    else:
        whole = reader.pinned_lines(sid, item.path)
        if whole is None or item.line_end > len(whole):
            return "not_found"
        lines = whole[item.line_start - 1 : item.line_end]
    if not _quote_on(lines, item.quote):
        return "quote_mismatch"
    if not received.covers(sid, item.path, item.line_start, item.line_end):
        return "not_received"
    return "ok"


def _touches_change(item: EvidenceItem, baseline: DiffBaseline) -> bool:
    if item.source == "base" or item.source.startswith("base@"):
        return True  # base evidence is, by construction, a removed row of this change
    if item.source.startswith("ref:"):
        return False
    changed = baseline.head_changed.get(item.path, set())
    return any(n in changed for n in range(item.line_start, item.line_end + 1))


# ── disposition ──────────────────────────────────────────────────────────────────────────────

LedgerMatcher = Callable[[Objection, RepoReadFields], "str | None"]
"""Rule 10's plug point: the settled-ledger id an objection repeats, or ``None``."""


@dataclass(frozen=True)
class DisposedObjection:
    objection: Objection
    fields: RepoReadFields
    disposition: Disposition
    reason: DispositionReason
    checks: tuple[tuple[EvidenceItem, Verified], ...] = ()
    ledger_id: str | None = None

    @property
    def evidence_ok(self) -> int:
        return sum(1 for _, v in self.checks if v == "ok")

    @property
    def evidence_total(self) -> int:
        return len(self.checks) + self.fields.malformed_evidence

    @property
    def counts_as_blocking(self) -> bool:
        return self.disposition in ("blocking", "needs_review")


@dataclass(frozen=True)
class DisposedReport:
    """The driver's decision on one review. Verdict, display and Issue creation read only this."""

    status: ObjectionParse
    items: tuple[DisposedObjection, ...]
    ledger_connected: bool
    ledger_matches: int = 0
    ledger_reopen_missing: int = 0

    @property
    def blocking(self) -> tuple[DisposedObjection, ...]:
        return tuple(d for d in self.items if d.counts_as_blocking)

    @property
    def preexisting(self) -> tuple[DisposedObjection, ...]:
        """Rule 4's pre-existing problems: the input to Issue creation (PR-5)."""
        return tuple(d for d in self.items if d.reason == "preexisting")


def _dispose_one(
    o: Objection,
    f: RepoReadFields,
    *,
    reader: RepoReader,
    baseline: DiffBaseline,
    received: ReceivedRanges,
) -> tuple[Disposition, DispositionReason, tuple[tuple[EvidenceItem, Verified], ...]]:
    checks = tuple(
        (e, check_evidence(e, reader=reader, baseline=baseline, received=received))
        for e in f.evidence
    )
    if f.preexisting is not None:
        return "advisory", "preexisting", checks
    if not o.blocks:
        return "advisory", "class_advisory", checks
    ok = [e for e, v in checks if v == "ok"]
    if not ok:
        return "advisory", "evidence_unverified", checks
    if not any(_touches_change(e, baseline) for e in ok):
        return "needs_review", "not_in_change", checks
    total = len(checks) + f.malformed_evidence
    return "blocking", ("evidence_ok" if len(ok) == total else "evidence_partial"), checks


def dispose(
    report: ObjectionReport,
    elements: Sequence[object],
    *,
    reader: RepoReader,
    baseline: DiffBaseline,
    received: ReceivedRanges,
    ledger: LedgerMatcher | None = None,
) -> DisposedReport:
    """Decide every objection's disposition. Raises :class:`ReviewFailedError` if a check breaks.

    ``elements`` is the raw objection array the report was parsed from, in the same order
    (``review_rounds.read_objection_block``). A length mismatch is a broken record, not a
    guess about which element belongs to which objection.
    """
    if report.status is ObjectionParse.MISSING:
        return DisposedReport(report.status, (), ledger_connected=ledger is not None)
    if len(elements) != len(report.objections):
        raise ReviewFailedError(
            f"objection record mismatch: {len(report.objections)} parsed, {len(elements)} raw"
        )
    items: list[DisposedObjection] = []
    matches = missing = 0
    try:
        for o, element in zip(report.objections, elements, strict=True):
            f = read_fields(element)
            disposition, reason, checks = _dispose_one(
                o, f, reader=reader, baseline=baseline, received=received
            )
            ledger_id = ledger(o, f) if ledger is not None else None
            if ledger_id is not None:
                matches += 1
                if f.reopens is None or f.reopens.ledger_id != ledger_id:
                    missing += 1
            items.append(DisposedObjection(o, f, disposition, reason, checks, ledger_id))
    except Exception as exc:  # any failure of the driver's own check: no verdict (msg-10571 §2'')
        raise ReviewFailedError(f"evidence check failed: {type(exc).__name__}: {exc}") from exc
    return DisposedReport(
        report.status,
        tuple(items),
        ledger_connected=ledger is not None,
        ledger_matches=matches,
        ledger_reopen_missing=missing,
    )


def derive_verdict_disposed(report: DisposedReport) -> ReviewEvent:
    """RC iff the report is unreadable or any objection's disposition counts as blocking."""
    if report.status is ObjectionParse.MISSING:
        return ReviewEvent.REQUEST_CHANGES
    return ReviewEvent.REQUEST_CHANGES if report.blocking else ReviewEvent.APPROVE


# ── display (rule 5 counts, rule 14 read list) ───────────────────────────────────────────────


def render_evidence_status(item: DisposedObjection) -> str:
    """``根拠 2/3 確認`` plus each failing item; never "verified" for a partial match."""
    lines = [
        f"根拠 {item.evidence_ok}/{item.evidence_total} 確認 ({item.disposition}: {item.reason})"
    ]
    for e, v in item.checks:
        if v != "ok":
            lines.append(f"- {e.source}:{e.path}:{e.line_start}-{e.line_end} → {v}")
    if item.fields.malformed_evidence:
        lines.append(f"- malformed evidence entries: {item.fields.malformed_evidence}")
    return "\n".join(lines)


def render_read_list(received: ReceivedRanges) -> str:
    """Rule 14: what the naysayer was given, from the record (not from its own account)."""
    rows = [f"- {source}:{path}" for source, path in received.paths()]
    return "読んだファイル (driver record):\n" + ("\n".join(rows) if rows else "- (none)")


__all__ = [
    "DiffBaseline",
    "DisposedObjection",
    "DisposedReport",
    "EvidenceItem",
    "ImpactScan",
    "LedgerMatcher",
    "Preexisting",
    "Reopens",
    "RepoReadFields",
    "RepoReadRulesError",
    "ReviewFailedError",
    "build_repo_read_preamble",
    "check_evidence",
    "derive_verdict_disposed",
    "diff_baseline",
    "dispose",
    "load_repo_read_rules",
    "read_fields",
    "render_evidence_status",
    "render_read_list",
]
