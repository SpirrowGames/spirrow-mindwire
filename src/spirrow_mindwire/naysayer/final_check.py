"""The PR gate's final check after the review-round cap (thread T-pr-gate-cap-final-closure-check).

Rulings: msg-12644 D-1..D-4 (Takahito, 2026-12-17) and msg-12781 (Takahito, 2026-12-18). Design:
Bohr v2 (msg-12676) .. v10 (msg-12805), go'd by Einstein after v10. This module holds the pure
parts of that design; the driver (:mod:`.pr_review`) does the I/O around them.

Markers (v9 §1, v10 §1): :func:`render_marker` / :func:`trusted_fc_markers`, the only reader
the state table and the tally use. Sidecar (v4 §1, v5 §1, v6 §3): ``<outbox>.final_check.jsonl``,
a file apart from the outbox so an older outbox reader is not stopped by these kinds;
:func:`parse_sidecar`. State table (v5 §2, v6 §1/§2): :func:`decide_state`. Model output (v2 §4,
v3 §2): :func:`judge_output`. Tally (v9 §2): :func:`tally`. Operator view:
``docs/pr-gate-final-check.md``.

What the driver guarantees and what it does not (v2 §4): it guarantees that every open blocking
objection and every hunk of the delta is answered, and that no answer outside the allowed set
passes. It cannot guarantee that the model's reading of the code is right.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, TypeGuard

# ---------------------------------------------------------------------------------------------
# Reason codes (every way the final check hands to the human).
# ---------------------------------------------------------------------------------------------

#: Before the model is called.
R_LEDGER_UNREADABLE = "ledger_unreadable"
R_LEDGER_OVER_BUDGET = "ledger_over_budget"
R_LAST_REVIEW_PARTIAL = "last_review_partial"
R_EMPTY_SET_UNEXPLAINED = "empty_set_unexplained"
R_IDS_INVALID = "ids_invalid"
R_FIX_OPTION_MISSING = "fix_option_missing"
R_CHANGED_AFTER_APPROVE = "changed_after_approve"
R_NO_OPEN_OBJECTIONS = "no_open_objections"
R_DELTA_UNREADABLE = "delta_unreadable"
R_BASE_MOVED = "base_moved"
R_PROMPT_OVER_BUDGET = "prompt_over_budget"
#: The call itself.
R_MODEL_UNAVAILABLE = "model_unavailable"
R_FINAL_CHECK_INTERRUPTED = "final_check_interrupted"
R_BACKEND_UNVERIFIED = "backend_unverified"
#: The model's answer.
R_UNPARSED = "final_check_unparsed"
R_OUTPUT_INCOMPLETE = "output_incomplete"
R_NOT_FIXED = "not_fixed"
R_UNCLEAR = "unclear"
R_BEYOND_FIX = "beyond_fix"
R_WEAKENS_VERIFICATION = "weakens_verification"
R_REGRESSION = "regression_in_delta"
#: Re-checked right before the post / on a later visit.
R_HEAD_MOVED = "head_moved"
R_CI_CHANGED = "ci_changed"
R_APPROVE_UNDELIVERED = "approve_undelivered"
R_SPENT = "final_check_spent"

OUTCOME_APPROVE = "approve"
OUTCOME_HUMAN = "human"

# ---------------------------------------------------------------------------------------------
# Markers.
# ---------------------------------------------------------------------------------------------

_CLAIM_RE = r"[0-9a-f]{32}"
_REASON_RE = r"[a-z][a-z_]*"
_MARKER_RE = re.compile(
    rf"^<!-- mindwire:final-check v1 claim=({_CLAIM_RE}) outcome=(approve|human) "
    rf"reasons=(-|{_REASON_RE}(?:,{_REASON_RE})*) head=([0-9a-f]{{40}}) -->$"
)
#: The verdict footer the driver puts on every posted body (``pr_review``'s
#: ``_insert_verdict_footer_before_marker``). Matched as a whole line.
_FOOTER_LINE_RE = re.compile(
    r"^<!-- mindwire:verdict head_sha=[A-Fa-f0-9]{7,40} "
    r"event=(APPROVE|REQUEST_CHANGES|COMMENT) -->$"
)
#: The cap escalation the gate posted before this feature (v3 §1 (c), v6 §2). Its fixed opening.
LEGACY_CAP_PREFIX = "Naysayer review-round cap reached for "
_LEGACY_CAP_PHRASE = "Escalating to the human (Tier-C) instead of spending another review"


def new_claim_id() -> str:
    import uuid

    return uuid.uuid4().hex


def render_marker(*, claim_id: str, outcome: str, reasons: Sequence[str], head_sha: str) -> str:
    """The one hidden line a final-check review carries. Raises on a value the parser would not
    read back (pinned by tests/test_final_check.py::test_render_marker_round_trips)."""
    csv = ",".join(reasons) if reasons else "-"
    line = (
        f"<!-- mindwire:final-check v1 claim={claim_id} outcome={outcome} "
        f"reasons={csv} head={head_sha} -->"
    )
    if _MARKER_RE.match(line) is None:
        raise ValueError(f"final-check marker would not parse: {line!r}")
    return line


class FcKind(Enum):
    APPROVE = "approve"
    HUMAN = "human"
    LEGACY = "legacy"


class FcState(Enum):
    APPROVED = "approved"
    DISMISSED = "dismissed"
    COMMENTED = "commented"


@dataclass(frozen=True)
class FcMarker:
    """One GitHub review accepted as final-check evidence by :func:`trusted_fc_markers`.

    ``claim_id`` is ``None`` only for :attr:`FcKind.LEGACY`."""

    kind: FcKind
    state: FcState
    claim_id: str | None
    reasons: tuple[str, ...]
    head_sha: str | None
    review_id: str | None
    commit_id: str | None


#: (marker outcome, review state) → FcState. Any other pair is not evidence (v10 §1).
_STATE_FOR = {
    ("approve", "APPROVED"): FcState.APPROVED,
    ("approve", "DISMISSED"): FcState.DISMISSED,
    ("human", "COMMENTED"): FcState.COMMENTED,
}


def _line_before_footer(body: str) -> tuple[str, list[str]] | None:
    """The last non-blank line above the single verdict-footer line, and the lines above it.

    ``None`` when the body has no footer line or more than one."""
    lines = re.split(r"\r\n?|\n", body)  # CR/LF only (not U+2028)
    footer_at = [i for i, line in enumerate(lines) if _FOOTER_LINE_RE.match(line.strip())]
    if len(footer_at) != 1:
        return None
    above = lines[: footer_at[0]]
    while above and not above[-1].strip():
        above.pop()
    if not above:
        return None
    return above[-1], above[:-1]


_FENCE_RE = re.compile(r"^( *)(`{3,}|~{3,})(.*)$")
_CONTAINER_RE = re.compile(r"^ *(?:>|[*+-](?: |$)|\d{1,9}[.)](?: |$))")


def _inside_fence(lines: Iterable[str]) -> bool:
    """True when the lines leave a code fence open, or when a fence's extent is ambiguous.

    Top level only: an opener or closer is indented at most 3 columns, whatever the opener's
    own indent; a closer uses the opener's character, is at least as long, and has nothing after
    it but spaces or tabs; a backtick opener's info string has no backtick. A fence run indented 4+
    outside a fence, or any fence run after a blockquote or list-item line, cannot be placed
    without the container and counts as open (rejected, the conservative side). Pinned by
    tests/test_final_check.py::test_trusted_markers_reject_fenced_marker."""
    open_fence: str | None = None
    container = False
    for raw in lines:
        line = raw.expandtabs(4)
        container = container or (open_fence is None and bool(_CONTAINER_RE.match(line)))
        match = _FENCE_RE.match(line)
        if open_fence is None:  # inside a fence a container prefix is literal content
            match = match or _FENCE_RE.match(_CONTAINER_RE.sub("", line))
        if match is None:
            continue
        if container and open_fence is None:
            return True
        indent, run, rest = len(match.group(1)), match.group(2), match.group(3)
        if open_fence is None:
            if indent > 3:
                return True
            if not (run[0] == "`" and "`" in rest):
                open_fence = run
        elif (
            indent <= 3
            and run[0] == open_fence[0]
            and len(run) >= len(open_fence)
            and not rest.strip(" \t")
        ):
            open_fence = None
    return open_fence is not None


def trusted_fc_markers(reviews: Iterable[Any], *, gate_login: str) -> list[FcMarker]:
    """Every review that counts as final-check evidence (v9 §1, v10 §1).

    A review counts only when all hold: (1) its author is ``gate_login``; (2) the marker is the
    whole last non-blank line above the single verdict footer, outside any code fence — the same
    text quoted elsewhere in a body, in a blockquote or in a fence is ignored; (3) the marker's
    outcome and the review state pair as approve/APPROVED, approve/DISMISSED or human/COMMENTED;
    (4) the claim id has the fixed form. The pre-feature cap escalation counts as
    :attr:`FcKind.LEGACY` when (1) holds, the review is COMMENTED, and the body opens with the
    fixed escalation text. Pinned by tests/test_final_check.py::test_trusted_markers_*.

    What this cannot reject (v10 §2): a well-formed but never-issued claim id posted by the gate
    login itself. That login is inside the trust boundary; there is no separate ledger of issued
    ids, so the evidence survives the loss of the sidecar.
    """
    out: list[FcMarker] = []
    for review in reviews:
        if getattr(review, "login", None) != gate_login:
            continue
        body = getattr(review, "body", None) or ""
        state = getattr(review, "state", "")
        review_id = getattr(review, "review_id", None)
        commit_id = getattr(review, "commit_id", None)
        if (
            state == "COMMENTED"
            and body.startswith(LEGACY_CAP_PREFIX)
            and _LEGACY_CAP_PHRASE in body.split("\n", 1)[0]
        ):
            out.append(
                FcMarker(FcKind.LEGACY, FcState.COMMENTED, None, (), None, review_id, commit_id)
            )
            continue
        found = _line_before_footer(body)
        if found is None:
            continue
        line, above = found
        match = _MARKER_RE.match(line)
        if match is None or _inside_fence(above):
            continue
        claim_id, outcome, csv, head_sha = match.groups()
        fc_state = _STATE_FOR.get((outcome, state))
        if fc_state is None:
            continue
        kind = FcKind.APPROVE if outcome == OUTCOME_APPROVE else FcKind.HUMAN
        reasons = () if csv == "-" else tuple(csv.split(","))
        out.append(FcMarker(kind, fc_state, claim_id, reasons, head_sha, review_id, commit_id))
    return out


# ---------------------------------------------------------------------------------------------
# Sidecar.
# ---------------------------------------------------------------------------------------------

SIDECAR_SUFFIX = ".final_check.jsonl"
SIDECAR_VERSION = 1
KIND_CLAIM = "fc_claim"
KIND_RESULT = "fc_result"
KIND_OVERRIDE = "fc_override"
_SIDECAR_KINDS = (KIND_CLAIM, KIND_RESULT, KIND_OVERRIDE)


class SidecarCorruptError(RuntimeError):
    """The sidecar failed validation. The final check does nothing until a person cleans it up
    (fail-closed, v6 §3; pinned by tests/test_final_check.py::test_sidecar_torn_tail_is_corrupt)."""


@dataclass
class ClaimRecord:
    claim_id: str
    pr: str
    head_sha: str
    result: str | None = None  # OUTCOME_APPROVE / OUTCOME_HUMAN
    result_reasons: tuple[str, ...] = ()
    result_card: dict[str, Any] = field(default_factory=dict)
    override_reason: str | None = None
    override_card: dict[str, Any] = field(default_factory=dict)

    @property
    def human_decided(self) -> bool:
        """An ``fc_override`` or an ``fc_result{human}``. Human wins over approve (v5 §2 B3)."""
        return self.override_reason is not None or self.result == OUTCOME_HUMAN

    def human_reasons(self) -> tuple[str, ...]:
        if self.override_reason is not None:
            return (self.override_reason,)
        return self.result_reasons

    def human_card(self) -> dict[str, Any]:
        return self.override_card if self.override_reason is not None else self.result_card


@dataclass
class SidecarState:
    claims: dict[str, ClaimRecord]  # claim_id → record

    def for_pr(self, pr: str) -> list[ClaimRecord]:
        return [c for c in self.claims.values() if c.pr == pr]


def sidecar_line(record: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(dict(record), ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def claim_record(*, claim_id: str, pr: str, head_sha: str) -> dict[str, Any]:
    return {
        "v": SIDECAR_VERSION,
        "kind": KIND_CLAIM,
        "claim_id": claim_id,
        "pr": pr,
        "head_sha": head_sha,
        "at": _now(),
    }


def result_record(
    *, claim_id: str, outcome: str, reasons: Sequence[str], card: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "v": SIDECAR_VERSION,
        "kind": KIND_RESULT,
        "claim_id": claim_id,
        "outcome": outcome,
        "reasons": list(reasons),
        "card": dict(card),
        "at": _now(),
    }


def override_record(*, claim_id: str, reason: str, card: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "v": SIDECAR_VERSION,
        "kind": KIND_OVERRIDE,
        "claim_id": claim_id,
        "outcome": OUTCOME_HUMAN,
        "reason": reason,
        "card": dict(card),
        "at": _now(),
    }


def parse_sidecar(data: bytes) -> SidecarState:
    """Validate the whole sidecar. Raises :class:`SidecarCorruptError` on a torn last line, a line
    that is not a JSON object, an unknown kind or version, a missing field, a duplicate claim, a
    result / override for an unknown claim, a second result for one claim, or an override whose
    outcome is not human. Appends only: a later ``fc_override`` never removes the result."""
    claims: dict[str, ClaimRecord] = {}
    if not data:
        return SidecarState(claims)
    if not data.endswith(b"\n"):
        raise SidecarCorruptError("final-check sidecar does not end with a newline (torn line)")
    for lineno, raw in enumerate(data.split(b"\n")[:-1], start=1):
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SidecarCorruptError(f"line {lineno}: not JSON ({exc})") from exc
        if not isinstance(rec, dict) or rec.get("v") != SIDECAR_VERSION:
            raise SidecarCorruptError(f"line {lineno}: not a v{SIDECAR_VERSION} object")
        kind = rec.get("kind")
        claim_id = rec.get("claim_id")
        if kind not in _SIDECAR_KINDS or not isinstance(claim_id, str):
            raise SidecarCorruptError(f"line {lineno}: unknown kind or no claim_id")
        if re.fullmatch(_CLAIM_RE, claim_id) is None:
            raise SidecarCorruptError(f"line {lineno}: malformed claim_id")
        if kind == KIND_CLAIM:
            pr, head = rec.get("pr"), rec.get("head_sha")
            if not isinstance(pr, str) or not isinstance(head, str) or claim_id in claims:
                raise SidecarCorruptError(f"line {lineno}: bad or duplicate fc_claim")
            claims[claim_id] = ClaimRecord(claim_id, pr, head)
            continue
        record = claims.get(claim_id)
        if record is None:
            raise SidecarCorruptError(f"line {lineno}: {kind} for an unknown claim")
        card = rec.get("card")
        if not isinstance(card, dict):
            raise SidecarCorruptError(f"line {lineno}: {kind} lacks a card")
        if kind == KIND_RESULT:
            outcome, reasons = rec.get("outcome"), rec.get("reasons")
            if (
                record.result is not None
                or outcome not in (OUTCOME_APPROVE, OUTCOME_HUMAN)
                or not isinstance(reasons, list)
                or not all(isinstance(r, str) for r in reasons)
            ):
                raise SidecarCorruptError(f"line {lineno}: bad or second fc_result")
            record.result = outcome
            record.result_reasons = tuple(reasons)
            record.result_card = card
            continue
        reason = rec.get("reason")
        if rec.get("outcome") != OUTCOME_HUMAN or not isinstance(reason, str) or not reason:
            raise SidecarCorruptError(f"line {lineno}: fc_override must be human with a reason")
        if record.override_reason is None:  # the first switch to the human is the one kept
            record.override_reason = reason
            record.override_card = card
    return SidecarState(claims)


# ---------------------------------------------------------------------------------------------
# State table (v5 §2, v6 §1/§2, v10 §1).
# ---------------------------------------------------------------------------------------------


class Action(Enum):
    REVISIT_HUMAN = "revisit_human"  # 1: decided and delivered — log only
    REPOST_HUMAN = "repost_human"  # 2: decided, not delivered — post the stored card again
    RESTORE_APPROVAL = "restore_approval"  # 3: the final APPROVE stands for this head
    OVERRIDE_HUMAN = "override_human"  # 4: write fc_override first, then post as in 2
    ENTRY = "entry"  # 5: no claim — the entry table decides


@dataclass(frozen=True)
class Decision:
    action: Action
    claim_id: str | None = None
    reasons: tuple[str, ...] = ()
    card: Mapping[str, Any] = field(default_factory=dict)
    #: Set when the claim is known only from a GitHub marker (the sidecar lost it): the driver
    #: re-appends ``fc_claim`` with this original head before the ``fc_override``.
    recover_head: str | None = None


def decide_state(
    *,
    pr: str,
    head_sha: str,
    sidecar: SidecarState,
    markers: Sequence[FcMarker],
    latest_verdict_review_id_on_head: str | None,
    ci_success: bool,
) -> Decision:
    """Rows 1..5 of the state table, first match wins, checked before the cap (v5 §2).

    Row 3 needs the sidecar's claim head, the marker's head, the review's commit and
    ``head_sha`` to agree; any disagreement is ``head_moved`` to the human.
    ``markers`` is :func:`trusted_fc_markers` over this PR's reviews; the caller has already
    stopped if the review list could not be read (v6 §1). ``latest_verdict_review_id_on_head`` is
    the id of the gate's newest APPROVED / CHANGES_REQUESTED review whose commit is ``head_sha``.

    Pinned row by row by tests/test_final_check.py::test_state_*.
    """
    records = sidecar.for_pr(pr)
    marker_claims = {m.claim_id for m in markers if m.claim_id is not None}
    claim_ids = {r.claim_id for r in records} | marker_claims
    legacy = any(m.kind is FcKind.LEGACY for m in markers)
    human_markers: set[str] = {
        m.claim_id
        for m in markers
        if m.kind is FcKind.HUMAN and m.state is FcState.COMMENTED and m.claim_id is not None
    }
    decided = [r for r in records if r.human_decided]
    human_decided = legacy or bool(decided) or bool(human_markers)
    if human_decided:
        # Delivered: a legacy escalation, or a trusted human marker for a decided claim (a
        # human marker alone is both the decision and its delivery).
        undelivered = [r for r in decided if r.claim_id not in human_markers]
        if legacy or not undelivered:
            return Decision(Action.REVISIT_HUMAN, claim_id=next(iter(sorted(claim_ids)), None))
        pending = undelivered[0]
        return Decision(
            Action.REPOST_HUMAN,
            claim_id=pending.claim_id,
            reasons=pending.human_reasons(),
            card=pending.human_card(),
        )
    if not claim_ids:
        return Decision(Action.ENTRY)
    # A claim exists and nobody has decided for the human yet.
    claim_id = sorted(claim_ids)[0]
    record = next((r for r in records if r.claim_id == claim_id), None)
    approvals = [m for m in markers if m.kind is FcKind.APPROVE and m.claim_id == claim_id]
    live = [m for m in approvals if m.state is FcState.APPROVED]
    if record is None or record.result is None:
        reason = R_FINAL_CHECK_INTERRUPTED if not approvals else R_SPENT
    elif not approvals:
        reason = R_APPROVE_UNDELIVERED
    elif not live:
        reason = R_SPENT  # dismissed
    else:
        on_head = [m for m in live if m.commit_id == head_sha and m.head_sha == head_sha]
        if not on_head or record.head_sha != head_sha:
            reason = R_HEAD_MOVED
        elif latest_verdict_review_id_on_head not in {m.review_id for m in on_head}:
            reason = R_SPENT  # a later verdict on this head superseded the final APPROVE
        elif not ci_success:
            reason = R_CI_CHANGED
        else:
            return Decision(Action.RESTORE_APPROVAL, claim_id=claim_id)
    if record is None:
        recover = approvals[0].head_sha
        return Decision(Action.OVERRIDE_HUMAN, claim_id, (reason,), {}, recover_head=recover)
    card = dict(record.result_card)
    return Decision(Action.OVERRIDE_HUMAN, claim_id=claim_id, reasons=(reason,), card=card)


# ---------------------------------------------------------------------------------------------
# The model's answer (v2 §4, v3 §2 B4).
# ---------------------------------------------------------------------------------------------

_STATUSES = ("fixed_per_min", "fixed_per_cut", "not_fixed", "unclear")
_EXTRA = ("none", "present", "unknown")


@dataclass(frozen=True)
class OpenObjection:
    """One open blocking objection put to the model, under the id the driver gave it."""

    obj_id: str
    fix_min: str
    fix_cut: str

    @property
    def min_usable(self) -> bool:
        return bool(self.fix_min.strip())

    @property
    def cut_usable(self) -> bool:
        cut = self.fix_cut.strip()
        return bool(cut) and not cut.lower().startswith("none:")


@dataclass(frozen=True)
class Judgement:
    outcome: str  # OUTCOME_APPROVE / OUTCOME_HUMAN
    reasons: tuple[str, ...]
    regressions: tuple[str, ...] = ()


def judge_output(
    text: str, *, objections: Sequence[OpenObjection], hunk_refs: Sequence[str]
) -> Judgement:
    """Decide APPROVE or human from the model's JSON. There is no third outcome (D-2).

    The answer must cover exactly the given objection ids and hunk refs, with no duplicates and
    no unknown references, every id a string and no JSON object key repeated; a ``fixed_*``
    item must name at least one hunk, and the hunk must name it back; ``fixed_per_min`` needs a
    usable ``fix_min`` and ``fixed_per_cut`` a usable ``fix_cut`` (non-empty, not ``none:``).
    Anything else is ``output_incomplete`` / ``final_check_unparsed``. APPROVE needs every item
    fixed, every hunk tied to a fix, no extra behaviour, no weakened verification and no
    regression. Pinned by tests/test_final_check.py::test_judge_*.
    """
    try:
        data = json.loads(_strip_fence(text), object_pairs_hook=_no_duplicate_keys)
    except ValueError:
        return Judgement(OUTCOME_HUMAN, (R_UNPARSED,))
    if not isinstance(data, dict):
        return Judgement(OUTCOME_HUMAN, (R_UNPARSED,))
    items, hunks, regressions = data.get("items"), data.get("hunks"), data.get("regressions")
    if (
        not isinstance(items, list)
        or not isinstance(hunks, list)
        or not isinstance(regressions, list)
    ):
        return Judgement(OUTCOME_HUMAN, (R_UNPARSED,))
    by_id = {o.obj_id: o for o in objections}
    want_refs = set(hunk_refs)
    item_hunks: dict[str, set[str]] = {}
    statuses: dict[str, str] = {}
    incomplete = Judgement(OUTCOME_HUMAN, (R_OUTPUT_INCOMPLETE,))
    for item in items:
        if not isinstance(item, dict):
            return incomplete
        obj_id, status, refs = item.get("obj_id"), item.get("status"), item.get("hunks")
        if not isinstance(obj_id, str) or obj_id not in by_id or obj_id in statuses:
            return incomplete
        if status not in _STATUSES or not _distinct_strs(refs, want_refs):
            return incomplete
        statuses[obj_id] = status
        item_hunks[obj_id] = set(refs)
    if set(statuses) != set(by_id):
        return incomplete
    hunk_fixes: dict[str, set[str]] = {}
    extra: dict[str, str] = {}
    weakens: dict[str, bool] = {}
    for hunk in hunks:
        if not isinstance(hunk, dict):
            return incomplete
        ref, fixes = hunk.get("ref"), hunk.get("fixes")
        ex, wk = hunk.get("extra_behavior"), hunk.get("weakens_verification")
        if (
            not isinstance(ref, str)
            or ref not in want_refs
            or ref in hunk_fixes
            or ex not in _EXTRA
            or not isinstance(wk, bool)
        ):
            return incomplete
        if not _distinct_strs(fixes, by_id):
            return incomplete
        hunk_fixes[ref] = set(fixes)
        extra[ref] = ex
        weakens[ref] = wk
    if set(hunk_fixes) != want_refs:
        return incomplete
    # items.hunks and hunks.fixes must describe the same relation.
    for obj_id, refs in item_hunks.items():
        if refs != {r for r, fixes in hunk_fixes.items() if obj_id in fixes}:
            return incomplete
    for obj_id, status in statuses.items():
        objection = by_id[obj_id]
        if status.startswith("fixed_") and not item_hunks[obj_id]:
            return incomplete
        if status == "fixed_per_min" and not objection.min_usable:
            return incomplete
        if status == "fixed_per_cut" and not objection.cut_usable:
            return incomplete
    found: list[str] = []
    for regression in regressions:
        if not isinstance(regression, dict) or not isinstance(regression.get("evidence"), str):
            return incomplete
        found.append(regression["evidence"])
    reasons: list[str] = []
    if any(s == "not_fixed" for s in statuses.values()):
        reasons.append(R_NOT_FIXED)
    if any(s == "unclear" for s in statuses.values()):
        reasons.append(R_UNCLEAR)
    if any(not fixes for fixes in hunk_fixes.values()) or any(e != "none" for e in extra.values()):
        reasons.append(R_BEYOND_FIX)
    if any(weakens.values()):
        reasons.append(R_WEAKENS_VERIFICATION)
    if found:
        reasons.append(R_REGRESSION)
    if reasons:
        return Judgement(OUTCOME_HUMAN, tuple(reasons), tuple(found))
    return Judgement(OUTCOME_APPROVE, ())


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A repeated key makes the answer ambiguous, so it does not parse (a ``ValueError``)."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return out


def _distinct_strs(value: Any, allowed: Iterable[str]) -> TypeGuard[list[str]]:
    """A list of distinct strings, each one of ``allowed``."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return False
    return len(set(value)) == len(value) and set(value) <= set(allowed)


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    match = re.fullmatch(r"```(?:json)?\s*\n(.*)\n```", stripped, flags=re.S)
    return match.group(1) if match else stripped


# ---------------------------------------------------------------------------------------------
# The delta L→H (v6 §5, v5 §5, v2 §3).
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DeltaFacts:
    """What the driver read about L→H. ``None`` means the read failed."""

    prev_merge_base: str | None  # compare(base, L).merge_base_commit
    now_merge_base: str | None  # compare(base, H).merge_base_commit
    prev_is_ancestor: bool | None  # L is an ancestor of H
    lists_complete: bool  # both PR file lists and the L...H list were read whole
    range_files: frozenset[str]  # files changed in L...H
    special_changes: tuple[str, ...]  # :func:`.interdiff.special_changes`
    #: compare(prev_merge_base, now_merge_base) said ``ahead``: the old merge-base is an ancestor
    #: of the new one. ``None`` = not read (same merge-base, or the read was skipped).
    base_advanced: bool | None = None


def check_delta(
    facts: DeltaFacts,
    *,
    interdiff_text: str | None,
    examined: frozenset[str],
    interdiff_reason: str = "",
) -> tuple[str, str] | None:
    """``None`` when the interdiff may be judged automatically, else ``(reason, detail)``.

    Same merge-base (v6 §5): the L-side and H-side PR diffs are M→L and M→H, so the interdiff
    compares each touched file's L and H versions directly. A moved merge-base (v13 §1) is judged
    only when the old merge-base is an ancestor of the new one AND the interdiff was built, i.e.
    :func:`.interdiff.build_interdiff` carried L's change onto the new base with no conflict; an
    unread merge-base, or one that did not advance, is ``base_moved``, and a conflict is
    ``delta_unreadable`` with the builder's detail. What makes the moved case safe is not a file
    set check: it is that both PR file lists are complete (``lists_complete``), that the builder
    visits every path of both lists (``examined`` is their union; a path in neither is its
    merge-base's content in L and in H, so it carries no PR change on either side), and
    :func:`.interdiff.special_changes`. The
    ``L...H ⊆ examined`` check is kept for the same merge-base only, where it is belt-and-braces
    (v5 §5); with a moved base L...H also holds the base's own changes. Pinned by
    tests/test_final_check.py::test_delta_* .
    """
    if facts.prev_merge_base is None or facts.now_merge_base is None:
        return (R_BASE_MOVED, "merge-base unread")
    moved = facts.prev_merge_base != facts.now_merge_base
    if moved and facts.base_advanced is not True:
        return (
            R_BASE_MOVED,
            f"{facts.prev_merge_base[:12]} != {facts.now_merge_base[:12]}"
            " (old merge-base not shown to be an ancestor of the new one)",
        )
    if facts.prev_is_ancestor is not True:
        return (R_DELTA_UNREADABLE, "L is not an ancestor of H")
    if not facts.lists_complete:
        return (R_DELTA_UNREADABLE, "file list incomplete")
    if interdiff_text is None:
        detail = f"interdiff not built: {interdiff_reason}" if interdiff_reason else ""
        return (R_DELTA_UNREADABLE, detail or "interdiff not built")
    if not moved:
        missing = sorted(facts.range_files - examined)
        if missing:
            return (R_DELTA_UNREADABLE, f"not examined: {', '.join(missing[:5])}")
    if facts.special_changes:
        return (
            R_DELTA_UNREADABLE,
            f"mode/binary/submodule: {', '.join(facts.special_changes[:5])}",
        )
    if not facts.range_files:
        return (R_DELTA_UNREADABLE, "empty delta")
    return None


# ---------------------------------------------------------------------------------------------
# Tally (v8 §1, v9 §2, v10 §1).
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tally:
    started: int
    approved: int
    human_decided: int
    human_delivered: int


def tally(
    *,
    sidecar: SidecarState,
    markers_by_pr: Mapping[tuple[str, int], Sequence[FcMarker]],
    pr_key: Mapping[str, tuple[str, int]],
) -> Tally:
    """Counts per (repository, PR number, claim id). Legacy escalations are not counted.

    ``markers_by_pr`` holds :func:`trusted_fc_markers` per PR; ``pr_key`` maps a sidecar ``pr``
    string to its (repository, number) key. Pinned by tests/test_final_check.py::test_tally_*.
    """
    started: set[tuple[str, int, str]] = set()
    approved: set[tuple[str, int, str]] = set()
    decided: set[tuple[str, int, str]] = set()
    delivered: set[tuple[str, int, str]] = set()
    for record in sidecar.claims.values():
        key = pr_key.get(record.pr)
        if key is None:
            continue
        triple = (*key, record.claim_id)
        started.add(triple)
        if record.human_decided:
            decided.add(triple)
    for (repo, number), markers in markers_by_pr.items():
        for m in markers:
            if m.kind is FcKind.LEGACY or m.claim_id is None:
                continue
            triple = (repo, number, m.claim_id)
            started.add(triple)
            if m.kind is FcKind.APPROVE and m.state is FcState.APPROVED:
                approved.add(triple)
            if m.kind is FcKind.HUMAN:
                decided.add(triple)
                delivered.add(triple)
    return Tally(len(started), len(approved), len(decided), len(delivered))
